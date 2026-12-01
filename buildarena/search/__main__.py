"""Run one search batch from a Python template and an optional JSON policy."""

import argparse
from importlib import import_module
import json
import os
from pathlib import Path

from . import run_batch, run_cma_search


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("template", help="Importable Python module exporting TEMPLATE")
    parser.add_argument("--out", required=True, type=Path, help="Persistent experiment directory")
    parser.add_argument("--policy", type=Path, help="Agent policy JSON file")
    parser.add_argument("--track-spec", type=Path, help="Extract named quantities for every recorded candidate")
    parser.add_argument("--chat", action="store_true", help="Hand the next strategy decision back to this chat")
    parser.add_argument("--reply", type=Path, help="JSON reply to the outstanding --chat request")
    parser.add_argument("--optimizer", choices=("policy", "cma-es"), default="policy")
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--simulation-batch-size", type=int, default=1,
                        help="Maximum prepared candidates to evaluate together in Besiege")
    parser.add_argument("--budget", type=int, help="Total policy-search trials across batches")
    parser.add_argument("--generations", type=int, help="Number of CMA-ES generations")
    parser.add_argument("--population", type=int, help="CMA-ES candidates per generation")
    parser.add_argument("--vary", nargs="+", help="Explicit ordered numeric parameters optimized by CMA-ES")
    parser.add_argument("--initial-sigma", type=float, default=0.25)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    if args.track_spec:
        os.environ["BUILDARENA_TRACK_SPEC"] = str(args.track_spec.resolve(strict=True))
    template = import_module(args.template).TEMPLATE
    rule = json.loads(args.policy.read_text(encoding="utf-8-sig")) if args.policy else None
    reply = None
    if args.reply:
        reply = json.loads(args.reply.read_text(encoding="utf-8-sig"))
        if not isinstance(reply, dict):
            parser.error("--reply requires a JSON object")
    if args.optimizer == "cma-es":
        if args.generations is None or not args.vary:
            parser.error("--optimizer cma-es requires --generations and --vary")
        if args.policy or args.chat or args.reply or args.budget is not None:
            parser.error("CMA-ES does not use --policy, --chat, --reply or --budget")
        result = run_cma_search(
            template, args.out, generations=args.generations, vary=args.vary,
            population_size=args.population, simulation_batch_size=args.simulation_batch_size,
            seed=args.seed, initial_sigma=args.initial_sigma,
        )
    else:
        if args.budget is None:
            parser.error("policy search requires --budget")
        if args.generations is not None or args.population is not None or args.vary:
            parser.error("--generations, --population and --vary require --optimizer cma-es")
        result = run_batch(template, args.out, budget=args.budget, batch_size=args.batch_size,
                           simulation_batch_size=args.simulation_batch_size, seed=args.seed, policy=rule,
                           chat=args.chat, reply=reply)
    summary = {k: result[k] for k in ("added", "remaining", "stop", "best")}
    added = result["added"]
    summary["trial_results"] = [
        {k: trial[k] for k in ("id", "status", "score", "metrics", "error") if k in trial}
        for trial in (result["trials"][-added:] if added else [])
    ]
    if result["stop"] == "awaiting_advice":
        summary["request_file"] = str((args.out / result["advice_request"]["file"]).resolve())
    if "needs_agent" in result:
        summary["needs_agent"] = result["needs_agent"]
    if "generation" in result:
        summary["generation"] = result["generation"]
    if "failures" in result:
        summary["failures"] = result["failures"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
