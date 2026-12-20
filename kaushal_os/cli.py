"""Command line: python -m kaushal_os <command>"""
from __future__ import annotations

import argparse
import json
import sys
import warnings
from datetime import datetime


def main(argv: list[str] | None = None) -> None:
    warnings.filterwarnings("ignore", category=FutureWarning)
    p = argparse.ArgumentParser(prog="kaushal_os", description="Kaushal OS prototype")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="run the full synthetic pipeline and write results/")
    d.add_argument("--out", default="results")
    d.add_argument("--history", type=int, default=2400)
    d.add_argument("--live", type=int, default=3000)
    d.add_argument("--coaching", type=int, default=900)
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--db", default=None, help="keep the run's SQLite database here")

    s = sub.add_parser("serve", help="start the API and owner dashboard")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--db", default="kaushal.db")

    cd = sub.add_parser("console-demo", help="build the synthetic NBFC organisation for the enterprise console")
    cd.add_argument("--db", default="kaushal.db")

    v = sub.add_parser("validate", help="validate Kaushal Skill YAML files")
    v.add_argument("files", nargs="+")

    sc = sub.add_parser("schema", help="print the Kaushal Skill JSON Schema")

    m = sub.add_parser("mine", help="mine skills from a WhatsApp export or JSONL file")
    m.add_argument("file")
    m.add_argument("--business", default="", help="business name as it appears in the export")
    m.add_argument("--tenant", default="my_shop")
    m.add_argument("--out", default="mined_skills")

    g = sub.add_parser("synth", help="write synthetic history (JSONL and a WhatsApp-style export)")
    g.add_argument("--vertical", default="d2c", choices=["d2c", "coaching", "nbfc"])
    g.add_argument("-n", type=int, default=1000)
    g.add_argument("--seed", type=int, default=7)
    g.add_argument("--out", default="data")

    a = p.parse_args(argv)
    if a.cmd == "demo":
        from .demo import run

        r = run(a.out, a.seed, a.history, a.live, a.coaching, a.db)
        print(open(f"{a.out}/REPORT.md", encoding="utf-8").read())
        print(f"metrics: {a.out}/metrics.json  ({r['seconds_total']} s)")
    elif a.cmd == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(a.db), host=a.host, port=a.port)
    elif a.cmd == "console-demo":
        from .api import create_app
        from .console_demo import build

        app = create_app(a.db)
        if app.state.gov.any_users():
            sys.exit(f"{a.db} already has an organisation; use a new --db")
        print(json.dumps(build(app.state.gov, app.state.eng), indent=2))
    elif a.cmd == "validate":
        from .skill_spec import validate

        bad = 0
        for f in a.files:
            rep = validate(open(f, encoding="utf-8").read())
            print(f"{f}: {'OK' if rep.ok else 'INVALID'}")
            for e in rep.errors:
                print(f"  error: {e}")
            for w in rep.warnings:
                print(f"  warning: {w}")
            bad += not rep.ok
        sys.exit(1 if bad else 0)
    elif a.cmd == "schema":
        from .skill_spec import json_schema

        print(json.dumps(json_schema(), indent=2, ensure_ascii=False))
    elif a.cmd == "mine":
        import os

        from .channels import parse_whatsapp_export, threads_from_jsonl
        from .engine import Engine

        raw = open(a.file, encoding="utf-8").read()
        threads = threads_from_jsonl(raw.splitlines()) if a.file.endswith(".jsonl") else \
            parse_whatsapp_export(raw, a.business)
        e = Engine(a.tenant)
        print(json.dumps(e.import_threads(threads)))
        res = e.mine()
        os.makedirs(a.out, exist_ok=True)
        for prop in res.proposals:
            with open(os.path.join(a.out, f"{prop.skill.skill}.yaml"), "w", encoding="utf-8") as f:
                f.write(prop.skill.to_yaml())
            ev = prop.skill.evidence
            print(f"{prop.skill.skill:<28} {ev.learned_from:>5} chats  {ev.coverage:6.1%} of volume  "
                  f"{prop.skill.category}")
        print(f"{len(res.proposals)} skills written to {a.out}/; {len(res.noise_ids)} chats left unclustered")
    elif a.cmd == "synth":
        import os

        from .synth import Generator, to_whatsapp_export, write_jsonl

        gen = Generator(a.vertical, a.seed)
        convs = gen.history(a.n, datetime(2026, 1, 1))
        os.makedirs(a.out, exist_ok=True)
        write_jsonl(convs, os.path.join(a.out, f"{a.vertical}_history.jsonl"))
        with open(os.path.join(a.out, f"{a.vertical}_whatsapp_export.txt"), "w", encoding="utf-8") as f:
            f.write(to_whatsapp_export(convs, gen.v["business"]))
        print(f"wrote {len(convs)} conversations to {a.out}/")


if __name__ == "__main__":
    main()
