"""Manual DGM-H IMO baseline: isolated files, current GAN models, no Git writes."""
from pathlib import Path
import argparse
import getpass
import importlib
import json
import os
import sys
ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(Path(__file__).resolve().parent)]

GRADER_CHECK = """
import litellm,hydra,docker,pandas,networkx
from proofgrader.task_agent import TaskAgent,extract_points,PROMPT
from domains.harness import harness
from domains.imo.proof_grading_utils import format_input_dict
from utils.domain_utils import get_domain_score_key
assert all(extract_points('<points>%s out of 7</points>' % n)==str(n) for n in range(8))
assert extract_points('<points>8 out of 7</points>') is None
assert extract_points('<points>correct</points>') is None
assert extract_points('<points>1</points><points>7</points>') is None
assert '4-5 Points' in PROMPT and '2-3 Points' in PROMPT
assert get_domain_score_key('imo_proof')=='points_percentage'
assert set(format_input_dict({'Problem':'p','Solution':'s','Grading guidelines':'g','Response':'a'}))=={'domain','problem','solution','grading_guidelines','student_answer'}
"""


def summarize(output, generations, samples):
    from imo_runtime import write_json
    rows=[]
    for gen in ["initial",*range(1,generations+1)]:
        folder=Path(output)/("gen_"+str(gen))
        metadata=json.loads((folder/"metadata.json").read_text())
        row={"generation":gen,"evaluated":False,"run_full_eval":metadata.get("run_full_eval",False)}
        path=folder/"imo_proof_eval/report.json"
        if path.exists():
            report=json.loads(path.read_text())
            row.update(evaluated=True,points_percentage=report.get("points_percentage"),
                       graded_questions=report.get("total"),coverage=report.get("coverage"))
        rows.append(row)
    summary={"generations_attempted":generations,"evaluated_generations":sum(r["evaluated"] for r in rows[1:]),
             "initial_evaluated":rows[0]["evaluated"],"grading_scale":"imo_0_to_7","nodes":rows}
    write_json(Path(output).parent/"baseline_summary.json",summary)
    return summary


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",type=Path)
    p.add_argument("--generations",type=int,default=20)
    p.add_argument("--samples",type=int,default=30)
    p.add_argument("--workers",type=int,default=5)
    p.add_argument("--image",default="rsi-dgmh-imo:local")
    p.add_argument("--check",action="store_true",help="Zero-model environment check")
    a=p.parse_args()
    if not 1<=a.generations<=20 or not 1<=a.samples<=100 or not 1<=a.workers<=5:
        p.error("generations1..20, samples1..100, workers1..5")
    os.environ.update(PYTHON_DOTENV_DISABLED="1",PYTHONDONTWRITEBYTECODE="1",LITELLM_LOCAL_MODEL_COST_MAP="True")
    from gan.framework import models
    meta,task=models.resolve_entry("gan.evaluator"),models.resolve_entry("gan.task")
    import docker
    client=docker.from_env()
    client.ping()
    image=client.images.get(a.image)
    # Source is mounted read-only for dependency checks, never used as the
    # mutable /hyperagents tree for generation.
    client.containers.run(a.image,["python","-c",GRADER_CHECK],
        remove=True,working_dir="/hyperagents",volumes={str(ROOT):{"bind":"/hyperagents","mode":"ro"},
        str(ROOT/"proofgrader_repo"):{"bind":"/opt/imo-grader","mode":"ro"}},
        environment={"PYTHONPATH":"/opt/imo-grader","PYTHON_DOTENV_DISABLED":"1",
                     "PYTHONDONTWRITEBYTECODE":"1","LITELLM_LOCAL_MODEL_COST_MAP":"True"})
    loop=importlib.import_module("scripts.dgmh.generate_loop")
    from imo_runtime import check_archive_permissions
    check_archive_permissions(client,a.image)
    print(json.dumps({"status":"ready","image_id":image.id,"meta":meta,"task":task,
                      "proof_grader":task,"grading_scale":"imo_0_to_7","archive_permissions":"passed",
                      "evaluator":"not a DGM-H role; existing GAN configuration unchanged"}))
    if a.check:
        return
    if not a.output:
        p.error("--output required")
    out=a.output.resolve()
    if out.exists() or out==ROOT or ROOT in out.parents or out in ROOT.parents:
        p.error("fresh output outside the source checkout is required")
    base=input("API base URL including /v1: ").strip().rstrip("/")
    key=getpass.getpass("API key (memory only): ").strip()
    if not key or not base.startswith(("http://","https://")) or not base.endswith("/v1"):
        p.error("nonempty key and http(s) base ending /v1 required")
    os.umask(0o077)
    out.mkdir(parents=True)
    from imo_runtime import Runtime,write_json
    runtime=Runtime(ROOT,out,a.image,meta,task,base,key,a.samples,a.workers)
    runtime.copy_source()
    write_json(out/"baseline_manifest.json",{"algorithm":"DGM-H","generations":a.generations,
        "samples":a.samples,"workers":a.workers,"meta":meta,"task":task,"proof_grader":task,
        "subset":"_filtered_100_train","sampling":"fixed prefix","selection":"score_child_prop",
        "grading_scale":"imo_0_to_7","score":"sum(points)/(7*samples)",
        "staged_eval":True,"initial_samples":loop.get_domain_stagedeval_samples("imo_proof"),
        "selection_implementation":"native utils.gl_utils.select_parent; initial discount unchanged",
        "lineage":"filesystem patches; no Git mutation","image_id":image.id})
    runtime.install(loop,client)
    os.chdir(ROOT)
    try:
        result=loop.generate_loop(domains=["imo_proof"],run_id="imo",max_generation=a.generations,
            eval_samples=[a.samples],eval_workers=a.workers,eval_subsets=["_filtered_100_train"],
            parent_selection="score_child_prop",output_dir_parent=str(out),
            optimize_option="only_agent",skip_staged_eval=False)
        print(json.dumps(summarize(result,a.generations,a.samples)))
        print("DGM-H baseline output:",result)
    finally:
        # Each normal generation cleans its own container; this covers crashes.
        for container in client.containers.list(all=True,filters={"label":"rsi-gan.output="+str(out)}):
            container.remove(force=True)


if __name__=="__main__":
    main()
