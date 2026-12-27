"""Package a verified report as one local HTML file with no service or network dependency."""

import argparse
from pathlib import Path

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

from gametrace.reward_acceptance import verify_report

PACKAGE = Path(__file__).resolve().parent
BASE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
 content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';
 base-uri 'none'">
<title>GameTrace · 奖励回归实测</title>
<style>{{ styles | safe }}</style>
</head>
<body>
<div class="grid-noise" aria-hidden="true"></div>
<header class="masthead">
<a class="brand" href="#overview"><span class="brand-mark">GT</span>
<span><strong>GameTrace</strong><small>reward regression</small></span></a>
<span>离线实测记录</span>
</header>
<main>{% block content %}{% endblock %}</main>
<script id="lab-archive" type="application/json">{{ data | tojson }}</script>
<script>{{ javascript | safe }}</script>
</body>
</html>"""


def check_report(data):
    if not isinstance(data, dict):
        return ["Expected a JSON report"]
    return verify_report(
        data, functional=not data.get("load_enabled", bool(data.get("performance")))
    )


def render_html(data):
    issues = check_report(data)
    if issues:
        raise ValueError("\n".join(issues))
    env = Environment(
        autoescape=True,
        loader=ChoiceLoader(
            [DictLoader({"base.html": BASE}), FileSystemLoader(PACKAGE / "templates")]
        ),
    )
    env.policies["json.dumps_kwargs"] = {"ensure_ascii": False, "indent": 2}
    static = PACKAGE / "static"
    return env.get_template("lab.html").render(
        data=data,
        styles="\n".join(
            (static / file).read_text(encoding="utf8") for file in ("styles.css", "lab.css")
        ),
        javascript=(static / "lab.js").read_text(encoding="utf8"),
    )


def export(data, path):
    page = render_html(data)
    with path.open("x", encoding="utf8") as file:
        file.write(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    from gametrace.lab_web import read_report

    export(read_report(args.report), args.output)


if __name__ == "__main__":
    main()
