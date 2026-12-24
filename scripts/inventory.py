#!/usr/bin/env python3
import argparse, hashlib, json, os, sqlite3, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime, timezone

IGNORE={".git",".vs","bin","obj",".code-inventory","node_modules","packages","__pycache__",
        ".venv","venv",".mypy_cache",".pytest_cache","dist","build",".next","coverage",
        ".quasar",".nuxt",".svelte-kit","out","target"}
LANG_BY_EXT={".cs":"cs",".py":"py",".js":"js",".jsx":"js",".mjs":"js",".cjs":"js",".ts":"js",".tsx":"js",".vue":"js"}
LANGS=sorted(set(LANG_BY_EXT.values()))
SCHEMA="""
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS nodes(id INTEGER PRIMARY KEY,parent_id INTEGER REFERENCES nodes(id) ON DELETE CASCADE,kind TEXT,name TEXT,path TEXT,symbol_key TEXT);
CREATE TABLE IF NOT EXISTS file_state(path TEXT PRIMARY KEY,sha256 TEXT NOT NULL,indexed_at TEXT NOT NULL,semantic_status TEXT DEFAULT 'none',language TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS functions(symbol_key TEXT PRIMARY KEY,node_id INTEGER REFERENCES nodes(id) ON DELETE CASCADE,name TEXT,signature TEXT,path TEXT,line INTEGER,description TEXT DEFAULT '',description_origin TEXT DEFAULT 'empty',language TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS calls(id INTEGER PRIMARY KEY,caller_symbol_key TEXT,callee_symbol_key TEXT,callee_name TEXT,path TEXT,line INTEGER,external INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_calls_caller ON calls(caller_symbol_key);
CREATE INDEX IF NOT EXISTS ix_calls_callee ON calls(callee_symbol_key);
CREATE TABLE IF NOT EXISTS sync_runs(id INTEGER PRIMARY KEY,started_at TEXT,git_head TEXT,dirty INTEGER,mode TEXT,changed_files INTEGER,deleted_files INTEGER,analyzer_status TEXT);
CREATE TABLE IF NOT EXISTS diagnostics(id INTEGER PRIMARY KEY,run_id INTEGER,severity TEXT,message TEXT,path TEXT);
"""
SEM_OK="ok"
MIGRATIONS={"file_state":{"semantic_status":"TEXT DEFAULT 'none'","language":"TEXT DEFAULT ''"},
            "functions":{"language":"TEXT DEFAULT ''"}}
def now(): return datetime.now(timezone.utc).isoformat()
def language(rel): return LANG_BY_EXT.get(Path(rel).suffix.lower(),"")
def which_tool(name):
 import shutil
 p=shutil.which(name)
 if p: return p
 if name=="dotnet":
  for cand in (os.environ.get("DOTNET_ROOT"), str(Path.home()/".dotnet")):
   if cand and (Path(cand)/"dotnet").exists(): return str(Path(cand)/"dotnet")
 base=Path.home()/".hermes/tools"
 if base.is_dir():
  for d in sorted(base.glob(name+"-*"),reverse=True):
   cand=d/"bin"/name
   if cand.exists(): return str(cand)
 return None
def db(root):
 p=root/".code-inventory/inventory.sqlite3";p.parent.mkdir(parents=True,exist_ok=True)
 c=sqlite3.connect(p);c.row_factory=sqlite3.Row;c.executescript(SCHEMA)
 for table,cols in MIGRATIONS.items():
  have={r[1] for r in c.execute("PRAGMA table_info("+table+")")}
  for col,spec in cols.items():
   if col not in have: c.execute("ALTER TABLE "+table+" ADD COLUMN "+col+" "+spec)
 return c
def git(root,*a):
 try:
  p=subprocess.run(["git","-C",str(root),*a],capture_output=True,text=True);return p.stdout.strip()
 except FileNotFoundError:return ""
def files(root):
 out=[]
 for base,dirs,names in os.walk(root):
  dirs[:]=[d for d in dirs if d not in IGNORE]
  for n in names:
   p=Path(base)/n
   if p.suffix.lower() in LANG_BY_EXT:out.append(p)
 return sorted(out)
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
def node(c,parent,kind,name,path=None,key=None):
 r=c.execute("SELECT id FROM nodes WHERE parent_id IS ? AND kind=? AND path IS ? AND symbol_key IS ?",(parent,kind,path,key)).fetchone()
 if r:
  c.execute("UPDATE nodes SET name=? WHERE id=?",(name,r[0]));return r[0]
 return c.execute("INSERT INTO nodes(parent_id,kind,name,path,symbol_key) VALUES(?,?,?,?,?)",(parent,kind,name,path,key)).lastrowid
def hierarchy(c,root,rel):
 p=node(c,None,"project",root.name,".",None)
 parts=Path(rel).parts
 for i,part in enumerate(parts[:-1]):p=node(c,p,"folder",part,Path(*parts[:i+1]).as_posix(),None)
 return node(c,p,"file",parts[-1],rel,None)
def diag(c,rid,rel,msg,severity="error"):
 c.execute("INSERT INTO diagnostics(run_id,severity,message,path) VALUES(?,?,?,?)",(rid,severity,msg,rel))
def mark(c,rel,status,sha=None):
 if sha is None:
  c.execute("UPDATE file_state SET semantic_status=? WHERE path=?",(status,rel))
 else:
  c.execute("INSERT OR REPLACE INTO file_state(path,sha256,indexed_at,semantic_status,language) VALUES(?,?,?,?,?)",(rel,sha,now(),status,language(rel)))
def cleanup_calls(c):
 c.execute("DELETE FROM calls WHERE caller_symbol_key IS NOT NULL AND caller_symbol_key NOT IN (SELECT symbol_key FROM nodes WHERE symbol_key IS NOT NULL)")
 c.execute("DELETE FROM calls WHERE external=0 AND callee_symbol_key IS NOT NULL AND callee_symbol_key NOT IN (SELECT symbol_key FROM functions)")
def apply_file(c,rid,rel,fnode,data):
 """Replace one file's semantic rows. Manual descriptions are captured before deletion."""
 lang=language(rel)
 prior={r["symbol_key"]:(r["description"],r["description_origin"]) for r in c.execute("SELECT symbol_key,description,description_origin FROM functions WHERE path=?",(rel,))}
 for s in [r["symbol_key"] for r in c.execute("SELECT symbol_key FROM functions WHERE path=?",(rel,))]:
  c.execute("DELETE FROM calls WHERE caller_symbol_key=?",(s,))
 c.execute("DELETE FROM functions WHERE path=?",(rel,))
 c.execute("DELETE FROM nodes WHERE path=? AND kind NOT IN ('file','folder','project')",(rel,))
 symnodes={}
 for d in data.get("declarations",[]):
  parent=symnodes.get(d.get("parent_symbol_key"),fnode)
  nid=node(c,parent,d.get("kind","member"),d.get("name","?"),rel,d.get("symbol_key"))
  if d.get("kind") in ("method","function","constructor","local_function","component","property") and d.get("symbol_key"):
   key=d["symbol_key"];desc,origin=prior.get(key,("","empty"));symnodes[key]=nid
   c.execute("INSERT OR REPLACE INTO functions(symbol_key,node_id,name,signature,path,line,description,description_origin,language) VALUES(?,?,?,?,?,?,?,?,?)",(key,nid,d.get("name"),d.get("signature"),rel,d.get("line"),desc,origin,lang))
 for x in data.get("calls",[]):
  c.execute("INSERT INTO calls(caller_symbol_key,callee_symbol_key,callee_name,path,line,external) VALUES(?,?,?,?,?,?)",(x.get("caller_symbol_key"),x.get("callee_symbol_key"),x.get("callee_name","?"),rel,x.get("line"),int(bool(x.get("external")))))
 for d in data.get("diagnostics",[]):
  diag(c,rid,rel,d.get("message",""),d.get("severity","warning"))
def analyzer_cmd(lang,root):
 """Project-wide analyzers ship with the skill; C# uses the copy inside the project."""
 skill=Path(__file__).resolve().parents[1]
 if lang=="py":
  p=skill/"analyzers/python/python_analyzer.py"
  return [sys.executable,str(p),"analyze-project","--root",str(root)] if p.exists() else None
 if lang=="js":
  p=skill/"analyzers/js/analyze.js";n=which_tool("node")
  return [n,str(p),"analyze-project","--root",str(root)] if p.exists() and n else None
 return None
def fnode_for(c,rel):
 r=c.execute("SELECT id FROM nodes WHERE kind='file' AND path=?",(rel,)).fetchone()
 return None if r is None else r[0]
def fail_group(c,rid,rels,warnings,msg,hashes,status):
 warnings.append(msg)
 for rel in rels:
  diag(c,rid,rel,msg);mark(c,rel,status,hashes.get(rel) if status=="unavailable" else None)
JS_DEPS_NOTICE="js: analyzer dependencies installed (@babel/parser)"
JS_DEPS_TIMEOUT_S=int(os.environ.get("CODE_INVENTORY_NPM_TIMEOUT","120"))
def ensure_js_deps(skill):
 """Install @babel/parser once when missing. Returns (ok, message, installed)."""
 js_dir=skill/"analyzers/js"
 parser=js_dir/"node_modules/@babel/parser"
 if parser.exists(): return True,None,False
 sub="ci" if (js_dir/"package-lock.json").exists() else "install"
 display="npm "+sub+" --prefix "+str(js_dir)
 missing="js: analyzer dependencies missing (@babel/parser); run: "+display
 npm=which_tool("npm")
 if not npm:
  return False,missing+"; npm not found on PATH",False
 try:
  p=subprocess.run([npm,sub,"--prefix",str(js_dir)],capture_output=True,text=True,
                   timeout=JS_DEPS_TIMEOUT_S)
 except subprocess.TimeoutExpired:
  return False,missing+"; install timed out after "+str(JS_DEPS_TIMEOUT_S)+"s",False
 except OSError as e:
  return False,missing+"; install could not start: "+str(e),False
 if p.returncode or not parser.exists():
  detail=((p.stderr or p.stdout or "").strip() or "no output")[:200]
  return False,missing+"; install failed (exit "+str(p.returncode)+"): "+detail,False
 warnings_msg=JS_DEPS_NOTICE+" via npm "+sub+"; continuing sync"
 return True,warnings_msg,True
CS_ANALYZER_TIMEOUT_S=int(os.environ.get("CODE_INVENTORY_ANALYZER_TIMEOUT","180"))
CS_ANALYZER_WORKERS=max(1,int(os.environ.get("CODE_INVENTORY_ANALYZER_WORKERS","4")))
CS_BATCH_SIZE=max(1,int(os.environ.get("CODE_INVENTORY_ANALYZER_BATCH","500")))
def cs_parse_jsonl(text):
 by={}
 for line in text.splitlines():
  line=line.strip()
  if not line: continue
  try: e=json.loads(line)
  except Exception as ex:
   return None,"invalid analyzer JSONL: "+str(ex)
  rel=e.get("path") if isinstance(e,dict) else None
  if isinstance(rel,str): by[rel.replace(os.sep,"/")]=e
 return by,None
def cs_analyze_batch(dn,analyzer,root,manifest,nfiles):
 """One analyze-project call for a manifest of files. Returns (entries_by_rel, error): a None
 entries with a None error means the analyzer has no analyze-project and per-file must take over;
 a failed run keeps the entries it already emitted so the per-file fallback only covers the rest."""
 timeout=max(CS_ANALYZER_TIMEOUT_S,20*nfiles)
 try:
  p=subprocess.run([dn,str(analyzer),"analyze-project","--root",str(root),"--files",str(manifest)],
                   capture_output=True,text=True,timeout=timeout)
 except subprocess.TimeoutExpired:
  return None,"batch analyzer timed out after "+str(timeout)+"s ("+str(nfiles)+" files)"
 except OSError as e:
  return None,"batch analyzer could not start: "+str(e)
 if p.returncode==2:
  print("  cs: analyzer has no analyze-project (exit 2); falling back to per-file",file=sys.stderr,flush=True)
  return None,None
 if p.returncode:
  err="batch analyzer exited "+str(p.returncode)+": "+((p.stderr or "").strip() or "no stderr")[:300]
  by,jerr=cs_parse_jsonl(p.stdout)
  if jerr is not None or not by: return None,err
  return by,err+"; keeping "+str(len(by))+" emitted file(s)"
 return cs_parse_jsonl(p.stdout)
def cs_analyze_one(dn,analyzer,root,rel):
 """One analyzer call, bounded. Returns (rel,data,error): a hung analyzer must not hang the sync."""
 try:
  p=subprocess.run([dn,str(analyzer),"analyze-file","--root",str(root),"--file",str(root/rel)],
                   capture_output=True,text=True,timeout=CS_ANALYZER_TIMEOUT_S)
 except subprocess.TimeoutExpired:
  return rel,None,"analyzer timed out after "+str(CS_ANALYZER_TIMEOUT_S)+"s (CODE_INVENTORY_ANALYZER_TIMEOUT)"
 except OSError as e:
  return rel,None,"analyzer could not start: "+str(e)
 if p.returncode:
  return rel,None,"analyzer exited "+str(p.returncode)+": "+((p.stderr or "").strip() or "no stderr")[:300]
 try:
  return rel,json.loads(p.stdout),None
 except Exception as e:
  return rel,None,"invalid analyzer JSON: "+str(e)
def run_cs(c,rid,root,rels,hashes,warnings,dn,analyzer):
 pending=[]
 for rel in rels:
  fnode=fnode_for(c,rel)
  if fnode is None: warnings.append(rel+": file node missing; skipped");continue
  if not analyzer.exists():
   warnings.append("Analyzer DLL missing; semantic indexing skipped for "+rel)
   diag(c,rid,rel,warnings[-1]);mark(c,rel,"unavailable",hashes[rel]);continue
  if not dn:
   warnings.append("dotnet not found (PATH, DOTNET_ROOT or ~/.dotnet); semantic indexing skipped for "+rel)
   diag(c,rid,rel,warnings[-1]);mark(c,rel,"unavailable",hashes[rel]);continue
  pending.append((rel,fnode))
 if not pending: return
 total=len(pending);step=max(1,total//10);fnodes=dict(pending);done=0
 def tick():
  nonlocal done;done+=1
  if done%step==0 or done==total:
   print("  cs: "+str(done)+"/"+str(total),file=sys.stderr,flush=True)
 def apply_ok(rel,data):
  try:
   with c: apply_file(c,rid,rel,fnodes[rel],data);mark(c,rel,SEM_OK,hashes[rel])
  except Exception as e:
   warnings.append(rel+": apply failed, previous rows kept: "+str(e));diag(c,rid,rel,warnings[-1]);mark(c,rel,"failed",hashes.get(rel))
 def per_file(items):
  if not items: return
  print("  cs: analyzing "+str(len(items))+" file(s) with "+str(CS_ANALYZER_WORKERS)+" worker(s)",file=sys.stderr,flush=True)
  with ThreadPoolExecutor(max_workers=CS_ANALYZER_WORKERS) as pool:
   futures=[pool.submit(cs_analyze_one,dn,analyzer,root,rel) for rel,_ in items]
   for fut in futures:
    rel,data,error=fut.result();tick()
    if error:
     warnings.append(rel+": "+error);diag(c,rid,rel,warnings[-1])
     mark(c,rel,"failed" if "timed out" not in error and "could not start" not in error else "unavailable",hashes.get(rel))
    else: apply_ok(rel,data)
 # Batch first: one process loads the solution once and analyzes every pending file, instead
 # of paying a Roslyn build host per file. A chunk that fails whole (unsupported analyzer,
 # timeout, crash) falls back to the per-file path without losing what the batch already emitted.
 print("  cs: analyzing "+str(total)+" file(s) in one process (analyze-project)",file=sys.stderr,flush=True)
 manifest=None;leftover=[]
 try:
  fd,manifest=tempfile.mkstemp(prefix="cs-manifest-",suffix=".txt");os.close(fd)
  for i in range(0,len(pending),CS_BATCH_SIZE):
   batch=pending[i:i+CS_BATCH_SIZE]
   with open(manifest,"w",encoding="utf-8") as f:
    for rel,_ in batch:f.write(rel+"\n")
   entries,error=cs_analyze_batch(dn,analyzer,root,manifest,len(batch))
   if entries is None and error is None: leftover.extend(batch);continue
   if error is not None:
    warnings.append("batch analyze-project failed, falling back to per-file: "+error)
   for rel,_ in batch:
    if entries is not None and rel in entries: apply_ok(rel,entries[rel]);tick()
    else: leftover.append((rel,fnodes[rel]))
 finally:
  if manifest:
   try: os.unlink(manifest)
   except OSError: pass
 per_file(leftover)
def run_project(c,rid,root,lang,rels,hashes,warnings):
 argv=analyzer_cmd(lang,root)
 if argv is None:
  fail_group(c,rid,rels,warnings,lang+": no analyzer available (see references/analyzer-contract.md)",hashes,"unavailable");return False
 if lang=="js":
  ok,msg,installed=ensure_js_deps(Path(__file__).resolve().parents[1])
  if not ok:
   fail_group(c,rid,rels,warnings,msg,hashes,"unavailable");return False
  if installed: warnings.append(msg)
 p=subprocess.run(argv,capture_output=True,text=True)
 if p.returncode:
  fail_group(c,rid,rels,warnings,lang+": analyzer exited "+str(p.returncode)+": "+(p.stderr.strip() or "no stderr")[:300],hashes,"failed");return True
 try: data=json.loads(p.stdout)
 except Exception as e:
  fail_group(c,rid,rels,warnings,lang+": invalid analyzer JSON: "+str(e),hashes,"failed");return True
 entries={}
 for e in data.get("files",[]):
  if isinstance(e,dict) and isinstance(e.get("path"),str): entries[e["path"].replace(os.sep,"/")]=e
 def errors(entry):
  return [d for d in (entry.get("diagnostics") or []) if isinstance(d,dict) and d.get("severity")=="error"]
 for rel in rels:
  if rel in entries: continue
  warnings.append(rel+": analyzer returned no entry");diag(c,rid,rel,warnings[-1]);mark(c,rel,"failed",hashes.get(rel))
 # The analyzer resolves the whole project, so its output for a file that did not change
 # is more current than what the index holds: a symbol this file calls may have been
 # renamed in a file that did change, and applying only `rels` left the old edge pointing
 # at a symbol that no longer exists, which cleanup_calls then deleted.
 for path,e in sorted(entries.items()):
  fnode=fnode_for(c,path)
  if fnode is None: continue
  errs=errors(e)
  try:
   with c:
    apply_file(c,rid,path,fnode,e)
    if path in rels: mark(c,path,"failed" if errs else SEM_OK,hashes.get(path))
  except Exception as ex:
   warnings.append(path+": apply failed, previous rows kept: "+str(ex));diag(c,rid,path,warnings[-1])
   mark(c,path,"failed",hashes.get(path));continue
  if errs and path in rels:
   warnings.append(path+": "+str(errs[0].get("message",""))[:200]);diag(c,rid,path,warnings[-1])
 return True
def sync(a):
 root=Path(a.root).resolve();c=db(root);wanted={a.lang} if getattr(a,"lang",None) else None
 allf=[p for p in files(root) if wanted is None or language(p.relative_to(root).as_posix()) in wanted]
 current={p.relative_to(root).as_posix():p for p in allf}
 old={r["path"]:(r["sha256"],r["semantic_status"]) for r in c.execute("SELECT path,sha256,semantic_status FROM file_state")}
 hashes={k:digest(v) for k,v in current.items()}
 changed=[k for k,v in hashes.items() if a.full or old.get(k,(None,None))[0]!=v]
 retried=[k for k,v in hashes.items() if k not in changed and old.get(k,(None,"none"))[1]!=SEM_OK]
 todo=[k for k in hashes if k in changed or k in retried]
 deleted=sorted(p for p in set(old)-set(current) if wanted is None or language(p) in wanted)
 head=git(root,"rev-parse","HEAD") or None;dirty=bool(git(root,"status","--porcelain"))
 rid=c.execute("INSERT INTO sync_runs(started_at,git_head,dirty,mode,changed_files,deleted_files,analyzer_status) VALUES(?,?,?,?,?,?,?)",(now(),head,int(dirty),"full" if a.full else "incremental",len(changed),len(deleted),"unavailable")).lastrowid
 for rel in deleted:
  c.execute("DELETE FROM nodes WHERE kind='file' AND path=?",(rel,));c.execute("DELETE FROM file_state WHERE path=?",(rel,))
 for rel in current:hierarchy(c,root,rel)
 cleanup_calls(c)
 warnings=[];dn=which_tool("dotnet");dll=root/".code-inventory/analyzer/CodeInventory.Analyzer.dll"
 groups={}
 for rel in todo: groups.setdefault(language(rel),[]).append(rel)
 attempted=False
 for lang,rels in sorted(groups.items()):
  if lang=="cs":
   run_cs(c,rid,root,sorted(rels),hashes,warnings,dn,dll);attempted=True
  elif run_project(c,rid,root,lang,sorted(rels),hashes,warnings): attempted=True
 with c: cleanup_calls(c)
 if not groups: status="ok"
 elif not attempted: status="unavailable"
 else: status="partial" if any(not w.startswith(JS_DEPS_NOTICE) for w in warnings) else "ok"
 c.execute("UPDATE sync_runs SET analyzer_status=? WHERE id=?",(status,rid));c.commit()
 print(json.dumps(dict(root=str(root),git_head=head,working_tree_dirty=dirty,discovered_files=len(allf),changed_files=len(changed),retried_files=len(retried),deleted_files=len(deleted),languages=sorted(groups),analyzer_status=status,warnings=warnings),indent=2))
def _sym_line(c,sym):
 r=c.execute("SELECT name,signature,path,line,language FROM functions WHERE symbol_key=?",(sym,)).fetchone()
 return r
def _resolve_symbol(c,needle):
 """Exact key, exact name, then a suffix/LIKE match. Returns (row, candidates)."""
 for sql,args in (("SELECT symbol_key,name,signature,path,line FROM functions WHERE symbol_key=?",(needle,)),
                  ("SELECT symbol_key,name,signature,path,line FROM functions WHERE name=?",(needle,)),
                  ("SELECT symbol_key,name,signature,path,line FROM functions WHERE symbol_key LIKE ? OR name LIKE ? ORDER BY path,line",("%."+needle,"%."+needle))):
  rows=list(c.execute(sql,args))
  if len(rows)==1: return rows[0],[]
  if len(rows)>1: return None,rows
 rows=list(c.execute("SELECT symbol_key,name,signature,path,line FROM functions WHERE symbol_key LIKE ? OR name LIKE ? ORDER BY path,line",("%"+needle+"%","%"+needle+"%")))
 if len(rows)==1: return rows[0],[]
 return None,rows
def impact(a):
 """Who breaks if this symbol changes: transitive callers, cheapest useful answer to that question."""
 root=Path(a.root).resolve();c=db(root)
 root_sym,cands=_resolve_symbol(c,a.symbol)
 if root_sym is None:
  if cands:
   print(f"`{a.symbol}` is ambiguous, {len(cands)} candidates — pass the full symbol_key:")
   for r in cands[:20]: print(f"- `{r['symbol_key']}` at {r['path']}:{r['line']}")
   if len(cands)>20: print(f"- … {len(cands)-20} more; refine the name")
  else:
   print(json.dumps({"error":"symbol not indexed","symbol":a.symbol},indent=2))
  raise SystemExit(2)
 out=[];budget=a.budget;used=0;edges=0;seen=set();frontier=[(root_sym["symbol_key"],0)]
 out.append(f"# Impact of `{root_sym['symbol_key']}` — {root_sym['path']}:{root_sym['line']} depth <= {a.depth}")
 out.append("")
 while frontier:
  sym,depth=frontier.pop(0)
  if depth>=a.depth: continue
  rows=list(c.execute("SELECT caller_symbol_key,callee_name,path,line FROM calls WHERE callee_symbol_key=? OR callee_name=?",(sym,sym)))
  for r in rows:
   key=(r["caller_symbol_key"],sym)
   if key in seen: continue
   seen.add(key);edges+=1
   fn=_sym_line(c,r["caller_symbol_key"]) if r["caller_symbol_key"] else None
   where=f"{r['path']}:{r['line']}" if r["path"] else (f"{fn['path']}:{fn['line']}" if fn and fn["line"] else "?")
   label=fn["name"] if fn else (r["callee_name"] or "?")
   line=f"{'  '*depth}- depth {depth+1}: `{label}` at {where}"
   if used+len(line)>budget:
    out.append(f"{'  '*depth}- … truncated at --budget {budget}; raise it or lower --depth")
    frontier=[];break
   out.append(line);used+=len(line)+1
   if r["caller_symbol_key"] and r["caller_symbol_key"]!=root_sym["symbol_key"]:
    frontier.append((r["caller_symbol_key"],depth+1))
 out.append("")
 if edges==0:
  out.append("no callers in the index: this looks like an entry point (HTTP route, test, CLI or public "
             "API), so nothing in the codebase depends on its signature. Callers outside the indexed "
             "languages or reached by dynamic dispatch are invisible here.")
 else:
  out.append(f"callers listed: {edges} (unresolved framework/dynamic calls are not edges)")
 print("\n".join(out))
def _resolve_ref(root,ref):
 """Prefer the branch the user named, but use its remote-tracking twin when the local one is behind:
 a stale local `main` silently turns a delta into the whole merge history."""
 remote = ref if "/" in ref else "origin/"+ref
 have_local = bool(git(root,"rev-parse","--verify","--quiet",ref+"^{commit}"))
 have_remote = bool(git(root,"rev-parse","--verify","--quiet",remote+"^{commit}"))
 if have_local and have_remote and git(root,"rev-list","--count",ref+".."+remote):
  return remote
 if have_local:
  return ref
 if have_remote:
  return remote
 return ref
def delta(a):
 """What this branch or working tree changed, and who outside the change calls it: the review pack."""
 root=Path(a.root).resolve();c=db(root)
 base=_resolve_ref(root,a.base)
 if a.worktree:
  names=[n for n in git(root,"diff","--name-only",base).splitlines() if n.strip()]
  untracked=[n for n in git(root,"ls-files","--others","--exclude-standard").splitlines() if n.strip()]
  # the index lives inside the repository and is not code: it would otherwise show up as a change
  names+=[n for n in untracked if not any(part in IGNORE for part in Path(n).parts)]
  label=f"{base} → working tree"
 else:
  names=[n for n in git(root,"diff","--name-only",base+"...HEAD").splitlines() if n.strip()]
  label=f"{base}...HEAD"
 seen=set();changed=[]
 for n in names:
  if n in seen: continue
  seen.add(n);changed.append(n)
 indexed={r["path"] for r in c.execute("SELECT path FROM file_state")}
 out=[f"# Delta {label} — {len(changed)} file(s) changed",""];used=0;budget=a.budget
 touched=set(changed)
 for path in sorted(changed):
  if path not in indexed:
   continue
  syms=list(c.execute("SELECT name,path,line,signature FROM functions WHERE path=? ORDER BY line",(path,)))
  if not syms: continue
  block=[f"## {path} — {len(syms)} symbol(s)"]
  for s in syms:
   outside=list(c.execute(
    "SELECT DISTINCT f.name,f.path,f.line FROM calls c JOIN functions f ON f.symbol_key=c.caller_symbol_key "
    "WHERE (c.callee_symbol_key IN (SELECT symbol_key FROM functions WHERE path=? AND name=?) OR c.callee_name=?) "
    "AND f.path<>? ORDER BY f.path,f.line",(path,s["name"],s["name"],path)))
   outside=[r for r in outside if r["path"] not in touched]
   head=f"- L{s['line']} `{s['name']}`"
   block.append(head+(" — called from outside the change:" if outside else ""))
   for r in outside[:a.max_callers]:
    block.append(f"  - {r['path']}:{r['line']} `{r['name']}`")
   if len(outside)>a.max_callers: block.append(f"  - … {len(outside)-a.max_callers} more caller(s)")
  text="\n".join(block)
  if used+len(text)>budget:
   out.append(f"## … truncated at --budget {budget}");break
  out.append(text);out.append("");used+=len(text)+1
 unin=[p for p in sorted(changed) if p not in indexed]
 if unin:
  out.append(f"## {len(unin)} changed file(s) not indexed (docs, config, generated)")
  for p in unin[:a.max_callers]: out.append(f"- {p}")
  if len(unin)>a.max_callers: out.append(f"- … {len(unin)-a.max_callers} more")
 print("\n".join(out))
def check(a):
 """Is the map current? Exit 1 when the index no longer matches the files on disk."""
 root=Path(a.root).resolve();c=db(root)
 disk={p.relative_to(root).as_posix():p for p in files(root)}
 old={r["path"]:r["sha256"] for r in c.execute("SELECT path,sha256 FROM file_state")}
 stale=sorted(k for k in old if k in disk and digest(disk[k])!=old[k])
 missing=sorted(k for k in old if k not in disk)
 unindexed=sorted(k for k in disk if k not in old)
 runs=c.execute("SELECT count(*) FROM sync_runs").fetchone()[0]
 last=dict(c.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()) if runs else None
 ok=not stale and not missing and not unindexed
 print(json.dumps({"ok":ok,"indexed_files":len(old),"on_disk":len(disk),"stale":stale[:a.limit],
                   "deleted_since_sync":missing[:a.limit],"never_indexed":unindexed[:a.limit],
                   "counts":{"stale":len(stale),"deleted":len(missing),"never_indexed":len(unindexed)},
                   "last_sync":last},indent=2))
 if not ok: raise SystemExit(1)
def main():
 p=argparse.ArgumentParser();s=p.add_subparsers(dest="cmd",required=True)
 for n in ["init","sync","status","search","callers","callees","verify","export","impact","delta","check"]:
  q=s.add_parser(n);q.add_argument("--root",default=".")
  if n=="sync":
   q.add_argument("--full",action="store_true");q.add_argument("--lang",choices=LANGS)
  if n=="search":
   q.add_argument("--query",required=True);q.add_argument("--lang",choices=LANGS)
  if n in ("callers","callees"):q.add_argument("--symbol",required=True)
  if n=="impact":
   q.add_argument("--symbol",required=True);q.add_argument("--depth",type=int,default=2)
   q.add_argument("--budget",type=int,default=6000)
  if n=="delta":
   q.add_argument("--base",default="main");q.add_argument("--worktree",action="store_true")
   q.add_argument("--budget",type=int,default=8000);q.add_argument("--max-callers",type=int,default=6)
  if n=="check":q.add_argument("--limit",type=int,default=10)
  if n=="export":q.add_argument("--output")
 a=p.parse_args();root=Path(a.root).resolve();c=db(root)
 if a.cmd=="init":print("Initialized",root/".code-inventory/inventory.sqlite3")
 elif a.cmd=="sync":sync(a)
 elif a.cmd=="status":
  print(json.dumps({"nodes":{r[0]:r[1] for r in c.execute("SELECT kind,count(*) FROM nodes GROUP BY kind")},"files":{r[0]:r[1] for r in c.execute("SELECT semantic_status,count(*) FROM file_state GROUP BY semantic_status")},"languages":{r[0]:r[1] for r in c.execute("SELECT language,count(*) FROM functions GROUP BY language")},"functions":c.execute("SELECT count(*) FROM functions").fetchone()[0],"calls":c.execute("SELECT count(*) FROM calls").fetchone()[0],"last_sync":dict(c.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()) if c.execute("SELECT count(*) FROM sync_runs").fetchone()[0] else None},indent=2))
 elif a.cmd=="search":
  sql="SELECT * FROM functions WHERE (name LIKE ? OR signature LIKE ? OR description LIKE ?)";args=["%"+a.query+"%"]*3
  if getattr(a,"lang",None): sql+=" AND language=?";args.append(a.lang)
  for r in c.execute(sql,args):print(json.dumps(dict(r)))
 elif a.cmd=="callers":
  for r in c.execute("SELECT c.*,f.name,f.path AS caller_path,f.language FROM calls c LEFT JOIN functions f ON f.symbol_key=c.caller_symbol_key WHERE c.callee_symbol_key=? OR c.callee_name=?",(a.symbol,a.symbol)):print(json.dumps(dict(r)))
 elif a.cmd=="callees":
  for r in c.execute("SELECT * FROM calls WHERE caller_symbol_key=?",(a.symbol,)):print(json.dumps(dict(r)))
 elif a.cmd=="verify":
  orphan=[r[0] for r in c.execute("SELECT f.symbol_key FROM functions f LEFT JOIN nodes n ON n.id=f.node_id WHERE n.id IS NULL")]
  badcaller=[r[0] for r in c.execute("SELECT id FROM calls WHERE caller_symbol_key IS NOT NULL AND caller_symbol_key NOT IN (SELECT symbol_key FROM nodes WHERE symbol_key IS NOT NULL)")]
  badcallee=[r[0] for r in c.execute("SELECT id FROM calls WHERE external=0 AND callee_symbol_key IS NOT NULL AND callee_symbol_key NOT IN (SELECT symbol_key FROM functions)")]
  nosem=[r[0] for r in c.execute("SELECT path FROM file_state WHERE semantic_status IS NOT 'ok' ORDER BY path")]
  ok=not orphan and not badcaller and not badcallee
  print(json.dumps({"ok":ok,"orphan_functions":orphan,"dangling_caller_edges":badcaller,"dangling_callee_edges":badcallee,"files_without_semantics":nosem},indent=2))
  if not ok:raise SystemExit(1)
 elif a.cmd=="export":
  obj={t:[dict(r) for r in c.execute("SELECT * FROM "+t)] for t in ["nodes","functions","calls","file_state"]}
  out=json.dumps(obj,indent=2)
  Path(a.output).write_text(out) if a.output else print(out)
 elif a.cmd=="impact":impact(a)
 elif a.cmd=="delta":delta(a)
 elif a.cmd=="check":check(a)
 c.close()
if __name__=="__main__":main()
