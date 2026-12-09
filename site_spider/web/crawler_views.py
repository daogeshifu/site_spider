"""Server-rendered catalog and profile screens, using the same data as the runner."""

from __future__ import annotations

import json
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode

from ..simulation.catalog import GROUPS, PLATFORMS, REVIEWED_ON, Platform

TEMPLATES = Path(__file__).with_name("templates")
GROUP_LABELS = dict(zip(GROUPS, ("搜索引擎", "国内 AI 引擎", "海外 AI 引擎", "社交平台")))
GROUP_ICONS = dict(zip(GROUPS, ("sitemap", "activity", "topology-star-3", "link")))


def _template(filename: str, **fields: str) -> str:
    return Template((TEMPLATES / filename).read_text(encoding="utf-8")).substitute(fields)


def _icon(name: str) -> str:
    return f'<svg class="icon" aria-hidden="true"><use href="/static/icons.svg#{name}"></use></svg>'


def _catalog(query: str) -> str:
    groups, filters = [], []
    for group, label in GROUP_LABELS.items():
        items = [p for p in PLATFORMS if p.group == group]
        filters.append(f'<button type="button" class="group-filter" data-group="{escape(group)}" aria-pressed="false">'
                       f'{_icon(GROUP_ICONS[group])}<span>{label}</span><b>{len(items)}</b></button>')
        rows = []
        for p in items:
            tokens = " ".join(a.token + " " + a.purpose for a in p.agents)
            choices = escape(json.dumps([(a.token, a.purpose) for a in p.agents], ensure_ascii=False))
            token = escape(p.agents[0].token)
            extra = f'<small>+{len(p.agents) - 1} 种标识</small>' if len(p.agents) > 1 else ""
            label_mode = "抓取 + 渲染" if p.render else p.identity if p.identity != "公开标识" else ""
            mode = f'<span class="mode-tag{" render-tag" if p.render else ""}">{escape(label_mode)}</span>' if label_mode else ""
            rows.append(
                f'<li data-search="{escape(" ".join([p.id, p.name, tokens, label, label_mode]))}" '
                f'data-render="{int(p.render is not None)}" data-agents="{choices}">'
                f'<a class="platform-link" href="/crawler-test/{p.id}{query}">'
                f'<span class="platform-info"><strong>{escape(p.name)}</strong>'
                f'<span class="platform-agent"><code>{token}</code>{extra}</span></span>{mode}'
                f'{_icon("chevron-right")}</a></li>'
            )
        groups.append(f'<section class="platform-group" data-category="{escape(group)}">'
                      f'<h3>{_icon(GROUP_ICONS[group])}{label}<span class="group-total">{len(items)}</span></h3>'
                      f'<ul>{"".join(rows)}</ul></section>')
    return _template("crawler-list.html", count=str(len(PLATFORMS)), group_count=str(len(GROUPS)),
                     render_count=str(sum(p.render is not None for p in PLATFORMS)),
                     filters="".join(filters), groups="".join(groups))


def _stage(kind: str, title: str, headers: dict) -> str:
    return _template("crawler-stage.html", kind=kind, title=title,
                     headers=escape(json.dumps(headers, ensure_ascii=False)), hidden="hidden" if kind == "render" else "")


def _profile(p: Platform, target: str, query: str, token: str | None) -> str:
    selected = p.agent(token) or p.agents[0]
    platforms = []
    for group, label in GROUP_LABELS.items():
        options = "".join(f'<option value="{v.id}"{" selected" if v == p else ""}>{escape(v.name)}</option>'
                          for v in PLATFORMS if v.group == group)
        platforms.append(f'<optgroup label="{label}">{options}</optgroup>')
    agents = "".join(f'<option value="{escape(a.token)}"{" selected" if a == selected else ""} '
                     f'data-headers="{escape(json.dumps(a.headers()))}">'
                     f'{escape(a.purpose)} · {escape(a.token)}</option>' for a in p.agents)
    sources = "".join(f'<a href="{escape(url)}" target="_blank" rel="noreferrer">{escape(label)}</a>'
                      for label, url in p.sources)
    stages = _stage("spider", "原始抓取", selected.headers())
    if p.render:
        stages += _stage("render", "JavaScript 渲染", {"User-Agent": p.render.user_agent})
    return _template("crawler-result.html", query=query, target=escape(target), platform_id=p.id, name=escape(p.name),
                     category=GROUP_LABELS[p.group], identity=escape(p.identity), description=escape(p.description),
                     sources=sources, reviewed=REVIEWED_ON, platforms="".join(platforms), agents=agents,
                     first_token=escape(selected.token), first_ua=escape(selected.user_agent),
                     capability="原始抓取与 JavaScript 渲染" if p.render else "原始 HTTP 抓取",
                     render_hidden="" if p.render else "hidden", stages=stages)


def crawler_page(platform: Platform | None, target: str = "", agent: str | None = None) -> str:
    query = "?" + escape(urlencode({"url": target})) if target else ""
    content = _profile(platform, target, query, agent) if platform else _catalog(query)
    title = f"{platform.name}爬虫模拟" if platform else "爬虫模拟"
    return _template("crawler.html", title=escape(title), content=content)
