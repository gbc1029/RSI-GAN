"""Container entry for the isolated IMO DGM-H baseline; no Git operations."""
from pathlib import Path
import argparse
import sys
ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(Path(__file__).resolve().parent)]
from meta_agent import MetaAgent
from imo_snapshot import snapshot, patch_between


def main():
    p=argparse.ArgumentParser()
    for name in ("model","chat_history_file","repo_path","evals_folder","outdir","git_dir","base_commit"):
        p.add_argument("--"+name,required=True)
    p.add_argument("--iterations_left",type=int)
    p.add_argument("--reasoning_effort",choices=("low","high","max"))
    a=p.parse_args()
    root=Path(a.repo_path).resolve()
    if root != Path("/hyperagents") or (root/".git").exists():
        p.error("snapshot baseline requires the isolated /hyperagents tree without .git")
    before=snapshot(root)
    agent=MetaAgent(model=a.model,chat_history_file=a.chat_history_file)
    agent.forward(repo_path=str(root),eval_path=a.evals_folder,iterations_left=a.iterations_left,
                  reasoning_effort=a.reasoning_effort)
    patch=patch_between(before,snapshot(root))
    out=Path(a.outdir)
    out.mkdir(parents=True,exist_ok=True)
    (out/"model_patch.diff").write_text(patch,encoding="utf-8")


if __name__=="__main__":
    main()
