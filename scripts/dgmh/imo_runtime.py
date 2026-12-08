"""Isolated compatibility adapter for the original DGM-H loop, IMO only.

Patches only the imported DGM-H loop's local call sites. Shared RSI-GAN modules
and configuration files are never edited. The source checkout is never mounted.
"""
from pathlib import Path
from types import SimpleNamespace
import csv
import io
import json
import os
import shutil
import tarfile
import tempfile
import uuid


def validate_grading(folder, samples):
    """Audit the numeric interface; partial coverage follows the shared report."""
    folder=Path(folder)
    def rows(path):
        with path.open(encoding="utf-8",newline="") as stream:
            data=list(csv.DictReader(stream))
        ids=[r["Problem ID"] for r in data]
        if len(data)>samples or len(set(ids))!=len(ids):
            raise ValueError("duplicate or excess IMO predictions: " + str(path))
        return data
    proofs=rows(folder/"predictions.csv")
    grades=rows(folder/"gradings/predictions.csv")
    if not {r["Problem ID"] for r in grades}<={r["Problem ID"] for r in proofs if r.get("prediction","").strip()}:
        raise ValueError("proof/grader question IDs differ")
    if any(r["prediction"].strip() and r["prediction"].strip() not in set("01234567") for r in grades):
        raise ValueError("grader must return integer 0..7; legacy labels are forbidden")
    points={r["Problem ID"]:int(r["prediction"].strip()) for r in grades if r["prediction"].strip()}
    report=json.loads((folder/"report.json").read_text(encoding="utf-8"))
    total=len(points)
    if (report.get("grading_scale")!="imo_0_to_7" or report.get("total")!=total
            or report.get("question_points")!=points
            or abs(report.get("points_percentage",-1)-(sum(points.values())/(7*total) if total else 0))>1e-12
            or abs(report.get("correct_percentage",-1)-(list(points.values()).count(7)/total if total else 0))>1e-12):
        raise ValueError("IMO 0..7 grading/report contract mismatch")
    return report


def write_json(path,value):
    Path(path).write_text(json.dumps(value,indent=2),encoding="utf-8")


class ModelView:
    def __init__(self, meta, task):
        self.entries={"dgmh.meta":meta,"dgmh.task":task}
    def resolve(self,key):
        return self.entries[key]["model"]
    def describe(self):
        return self.entries


class Container:
    def __init__(self, raw, runtime):
        self.raw,self.runtime=raw,runtime
    def __getattr__(self,name):
        return getattr(self.raw,name)
    def put_archive(self,path,data):
        # Shared copy_to_container stamps root ownership. Preserve private
        # modes, but make uploaded files belong to this non-root container user.
        payload=data.read() if hasattr(data,"read") else data
        output=io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(payload),mode="r:*") as source:
            with tarfile.open(fileobj=output,mode="w") as target:
                for member in source:
                    member.uid,member.gid=os.getuid(),os.getgid()
                    member.uname=member.gname=""
                    target.addfile(member,source.extractfile(member) if member.isfile() else None)
        return self.raw.put_archive(path,output.getvalue())
    def exec_run(self, cmd, **kwargs):
        if isinstance(cmd,list) and cmd[:2] in (["git","reset"],["git","clean"]):
            return SimpleNamespace(exit_code=0,output=b"DGM-H snapshot: next container restores pristine source; no Git reset/clean.\n")
        is_meta=isinstance(cmd,list) and "scripts/dgmh/run_meta_agent.py" in cmd
        if is_meta:
            cmd=list(cmd)
            cmd[cmd.index("scripts/dgmh/run_meta_agent.py")]="scripts/dgmh/run_snapshot_meta.py"
            effort=self.runtime.meta.get("reasoning_effort")
            if effort:
                cmd += ["--reasoning_effort",effort]
        # Secrets exist only in the parent and these process environments,
        # not Docker image/container config, command arguments, files or logs.
        environment=dict(kwargs.pop("environment",{}) or {})
        environment.update(self.runtime.environment)
        try:
            result=self.raw.exec_run(cmd,environment=environment,**kwargs)
        finally:
            if is_meta:
                self.runtime.restore_frozen()
        # Preserve native handling: callers inspect/log exit codes themselves.
        return result


def check_archive_permissions(client,image):
    """Exercise the real shared upload path as the runtime user; no LLM calls."""
    from utils.docker_utils import copy_to_container
    raw=client.containers.run(image,detach=True,command=["tail","-f","/dev/null"],
        user=str(os.getuid())+":"+str(os.getgid()),working_dir="/tmp",network_disabled=True,
        labels={"rsi-gan.baseline":"dgmh-permission-check"})
    try:
        container=Container(raw,SimpleNamespace(environment={}))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            root.chmod(0o700)
            evidence=root/"evidence.txt"
            evidence.write_text("private archive readable",encoding="utf-8")
            evidence.chmod(0o600)
            copy_to_container(container,root,"/tmp/dgmh-permission-probe",verbose=False)
            result=container.exec_run(["python","-c",
                "import os,stat; from pathlib import Path; "
                "p=Path('/tmp/dgmh-permission-probe'); f=p/'evidence.txt'; "
                "assert p.stat().st_uid==os.getuid(); "
                "assert stat.S_IMODE(p.stat().st_mode)==0o700; "
                "assert stat.S_IMODE(f.stat().st_mode)==0o600; "
                "assert f.read_text()=='private archive readable'"],workdir="/tmp")
            if result.exit_code:
                raise RuntimeError("DGM-H archive permission check failed: "+result.output.decode(errors="replace"))
    finally:
        raw.remove(force=True)


class Runtime:
    def __init__(self,repo,output,image,meta,task,base,key,samples,workers):
        self.repo=Path(repo).resolve()
        self.output=Path(output).resolve()
        if self.output==self.repo or self.repo in self.output.parents or self.output in self.repo.parents:
            raise ValueError("baseline output must be outside source checkout")
        self.image,self.meta,self.task=image,meta,task
        self.samples,self.workers=samples,workers
        self.pristine=self.output/"pristine"
        self.worktree=None
        self.loop=None
        self.environment={"OPENAI_API_BASE":base,"OPENAI_API_KEY":key,
            "HOME":"/tmp",
            "PYTHON_DOTENV_DISABLED":"1","PYTHONDONTWRITEBYTECODE":"1",
            "LITELLM_LOCAL_MODEL_COST_MAP":"True","GAN_LLM_TIMEOUT_S":"600"}

    def copy_source(self):
        self.pristine.mkdir(parents=True)
        ignore=shutil.ignore_patterns(".git",".env","__pycache__","*.pyc","outputs","tests","work","venv*",".tmp*")
        for name in ("agent","utils","gan","domains/imo","scripts/dgmh"):
            shutil.copytree(self.repo/name,self.pristine/name,ignore=ignore)
        shutil.copyfile(self.repo/"domains/__init__.py",self.pristine/"domains/__init__.py") if (self.repo/"domains/__init__.py").exists() else None
        for name in ("harness.py","report.py","task_worker.py"):
            shutil.copyfile(self.repo/"domains"/name,self.pristine/"domains"/name)
        for name in ("task_agent.py","requirements.txt"):
            shutil.copyfile(self.repo/name,self.pristine/name)
        shutil.copytree(self.repo/"proofgrader_repo/proofgrader",self.pristine/"proofgrader",ignore=ignore)
        from utils.gl_utils import get_readme_description
        readme=get_readme_description(ensemble=False,edit_select_parent=False)
        (self.pristine/"README.md").write_text(readme,encoding="utf-8")

    def setup_initial(self,output_dir,domains,**kwargs):
        if domains != ["imo_proof"] or kwargs.get("resume"):
            raise ValueError("this isolated baseline supports fresh imo_proof runs only")
        self.worktree=Path(output_dir).resolve()/"gen_initial/hyperagents"
        if self.worktree.exists():
            raise ValueError("fresh DGM-H working tree required")
        self.worktree.parent.mkdir(parents=True,exist_ok=True)
        shutil.copytree(self.pristine,self.worktree)
        initial=Path(output_dir)/"gen_initial"
        raw=self.build_container(self.client,str(self.worktree),None,"dgmh-initial-"+uuid.uuid4().hex[:12])
        try:
            from utils.domain_utils import get_domain_stagedeval_samples
            self.eval_agent(raw,"/tmp/",str(initial),"imo_proof",
                            get_domain_stagedeval_samples("imo_proof"),self.workers)
        finally:
            from utils.docker_utils import cleanup_container
            cleanup_container(raw)
        write_json(initial/"metadata.json",{"run_eval":True,"run_full_eval":False,"valid_parent":True,
                    "prev_patch_files":[],"curr_patch_files":[],"parent_genid":None})
        return str(self.worktree),"filesystem-snapshot"

    def restore(self,root):
        root=Path(root).resolve()
        if root != self.worktree or not root.is_relative_to(self.output) or root==self.repo:
            raise ValueError("refused to restore a path outside the isolated worktree")
        if root.exists():
            shutil.rmtree(root)
        shutil.copytree(self.pristine,root)

    def restore_frozen(self):
        # A meta agent may edit the run copy, but cannot alter its own benchmark.
        for name in ("domains","proofgrader"):
            target=self.worktree/name
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                shutil.rmtree(target)
            shutil.copytree(self.pristine/name,target)
        from imo_snapshot import CONTROL_FILES
        for name in CONTROL_FILES:
            shutil.copyfile(self.pristine/name,self.worktree/name)

    def build_container(self,client,repo_path,image_name,container_name,**kwargs):
        self.restore(repo_path)
        client.images.get(self.image)  # Explicit prebuilt image, never stale hyperagents fallback.
        raw=client.containers.run(self.image,name=container_name,detach=True,
            command=["tail","-f","/dev/null"],network_mode="host",working_dir="/hyperagents",
            user=str(os.getuid())+":"+str(os.getgid()),
            volumes={str(self.worktree):{"bind":"/hyperagents","mode":"rw"}},
            labels={"rsi-gan.baseline":"dgmh-imo","rsi-gan.output":str(self.output)})
        return Container(raw,self)

    def apply_patches(self,container,patch_files,**kwargs):
        for path in patch_files or []:
            data=Path(path).read_bytes()
            if not data.strip():
                continue
            tar_bytes=io.BytesIO()
            with tarfile.open(fileobj=tar_bytes,mode="w") as archive:
                info=tarfile.TarInfo("dgmh-lineage.patch")
                info.size=len(data)
                archive.addfile(info,io.BytesIO(data))
            if not container.put_archive("/tmp",tar_bytes.getvalue()):
                raise RuntimeError("could not stage lineage patch")
            container.exec_run(["patch","--batch","--forward","-p1","-i","/tmp/dgmh-lineage.patch"],workdir="/hyperagents")
        return "filesystem-snapshot"

    def eval_agent(self,container,container_output_folder,gen_output_dir,domain,
                   eval_samples=-1,eval_workers=5,eval_subset="_filtered_100_train",eval_test=False):
        if domain!="imo_proof" or eval_test:
            raise ValueError("IMO train-only baseline")
        from utils.docker_utils import copy_from_container
        folder="/tmp/imo_proof_eval"
        for limit,command in (("18000",["python","-m","domains.harness","--agent_path","./task_agent.py",
                "--output_dir","/tmp/","--run_id","imo_proof_eval","--domain","imo_proof",
                "--num_samples",str(eval_samples),"--num_workers",str(eval_workers),
                "--subset","_filtered_100_train","--model",self.task["model"]]),
                ("10800",["python","-m","domains.report","--domain","imo_proof","--dname",folder,
                 "--model",self.task["model"]])):
            result=container.exec_run(["timeout",limit]+command,workdir="/hyperagents")
            # Container content is task evidence, not credentials.
            Path(gen_output_dir).mkdir(parents=True,exist_ok=True)
            with (Path(gen_output_dir)/"baseline_eval.log").open("ab") as stream:
                stream.write(result.output)
        target=Path(gen_output_dir)/"imo_proof_eval"
        copy_from_container(container,folder,str(target))
        try:
            report=validate_grading(target,eval_samples)
            audit={"status":"passed","total":report["total"],"expected_samples":eval_samples}
        except Exception as exc:
            audit={"status":"failed","error":type(exc).__name__+": "+str(exc)}
        # Diagnostics only: never change native report/metadata/selection.
        write_json(Path(gen_output_dir)/"grading_interface_audit.json",audit)

    def install(self,loop,client):
        self.loop,self.client=loop,client
        loop.docker=SimpleNamespace(DockerClient=lambda:client)
        loop.model_registry=ModelView(self.meta,self.task)
        loop.setup_initial_gen=self.setup_initial
        loop.build_container=self.build_container
        loop.apply_diffs_container=self.apply_patches
        loop.eval_produced_agent=self.eval_agent
        # Plotting is presentation only; preserve archive/selection and avoid
        # introducing pygraphviz as a runtime prerequisite for this backup run.
        for name in ("plot_progress_single","plot_progress_together","visualize_archive_single","visualize_archive_together"):
            setattr(loop,name,lambda *args,**kwargs: None)
