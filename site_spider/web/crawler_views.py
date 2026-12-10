"""Server-rendered catalog and profile screens, using the same data as the runner."""

from __future__ import annotations

import json
from functools import lru_cache
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode

from ..simulation.catalog import GROUPS, PLATFORMS, REVIEWED_ON, Agent, Platform

TEMPLATES = Path(__file__).with_name("templates")
GROUP_LABELS = dict(zip(GROUPS, ("搜索引擎", "国内 AI 引擎", "海外 AI 引擎", "社交平台")))
GROUP_ICONS = dict(zip(GROUPS, ("sitemap", "activity", "topology-star-3", "link")))


@lru_cache(maxsize=16)
def _load_template(filename: str) -> Template:
    return Template((TEMPLATES / filename).read_text(encoding="utf-8"))


def _template(filename: str, **fields: str) -> str:
    return _load_template(filename).substitute(fields)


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
            if p.has_dual_device:
                tokens += " pc desktop 桌面 mb mobile 移动 双端"
            choices = escape(json.dumps([(a.id, a.purpose, a.token) for a in p.agents], ensure_ascii=False))
            token = escape(p.agents[0].token)
            if p.has_dual_device:
                extra = "<small>PC / MB 双端</small>"
            elif len(p.agents) > 1:
                extra = f"<small>+{len(p.agents) - 1} 种标识</small>"
            else:
                extra = ""
            label_mode = "抓取 + 渲染" if p.render else p.identity if p.identity != "公开标识" else ""
            mode = f'<span class="mode-tag{" render-tag" if p.render else ""}">{escape(label_mode)}</span>' if label_mode else ""
            rows.append(
                f'<li data-search="{escape(" ".join([p.id, p.name, tokens, label, label_mode]))}" '
                f'data-render="{int(p.render is not None)}" data-dual="{int(p.has_dual_device)}" data-agents="{choices}">'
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


def _ua_entries(p: Platform, agents: list[Agent]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for agent in agents:
        render_agent = p.render_for(agent)
        prefix = f"{agent.device_label} · " if agent.device_label else ""
        crawl_label = f"{prefix}原始抓取" if (render_agent and render_agent != agent) or len(agents) > 1 else (
            agent.device_label or "User-Agent"
        )
        entries.append({"label": crawl_label, "ua": agent.user_agent})
        if render_agent and render_agent != agent:
            entries.append({"label": f"{prefix}JS 渲染 ({render_agent.token})", "ua": render_agent.user_agent})
    return entries


def _badges_for(p: Platform, agents: list[Agent]) -> list[str]:
    badges: list[str] = []
    for agent in agents:
        if not agent.device_label:
            continue
        render_agent = p.render_for(agent)
        if render_agent is not None:
            vp = agent.viewport
            badges.append(f"{agent.device_short} · {vp['width']}×{vp['height']}")
        else:
            badges.append(agent.device_label)
    return badges


def _render_badges_html(badges: list[str]) -> str:
    return "".join(f"<span>{escape(badge)}</span>" for badge in badges)


def _render_uas_html(entries: list[dict[str, str]]) -> str:
    if len(entries) == 1 and entries[0]["label"] == "User-Agent":
        return f'<code>{escape(entries[0]["ua"])}</code>'
    return "".join(
        f'<div class="ua-item"><small>{escape(item["label"])}</small><code>{escape(item["ua"])}</code></div>'
        for item in entries
    )


def _agent_option(
    value: str,
    label: str,
    selected: bool,
    token: str,
    headers: dict[str, str],
    render_headers: dict[str, str],
    badges: list[str],
    uas: list[dict[str, str]],
    capability: str,
    mode: str,
) -> str:
    return (
        f'<option value="{escape(value)}"{" selected" if selected else ""} '
        f'data-token="{escape(token)}" '
        f'data-headers="{escape(json.dumps(headers, ensure_ascii=False))}" '
        f'data-render-headers="{escape(json.dumps(render_headers, ensure_ascii=False))}" '
        f'data-badges="{escape(json.dumps(badges, ensure_ascii=False))}" '
        f'data-uas="{escape(json.dumps(uas, ensure_ascii=False))}" '
        f'data-capability="{escape(capability)}" '
        f'data-mode="{escape(mode)}">'
        f'{escape(label)}</option>'
    )


def _profile(p: Platform, target: str, query: str, token: str | None) -> str:
    platforms = []
    for group, label in GROUP_LABELS.items():
        options = "".join(f'<option value="{v.id}"{" selected" if v == p else ""}>{escape(v.name)}</option>'
                          for v in PLATFORMS if v.group == group)
        platforms.append(f'<optgroup label="{label}">{options}</optgroup>')

    agent_options: list[str] = []
    if p.has_dual_device:
        desktop, mobile = p.dual_agents()
        cleaned = (token or "").strip()
        if not cleaned or cleaned.lower() in ("both", "all", "dual"):
            selected_value = "both"
        else:
            matched = p.agent(cleaned)
            selected_value = matched.id if matched else "both"

        pc_render = p.render_for(desktop)
        mb_render = p.render_for(mobile)
        dual_badges = _badges_for(p, [desktop, mobile])
        dual_uas = _ua_entries(p, [desktop, mobile])
        dual_cap = "PC + 移动双端原始抓取与 JavaScript 渲染"
        agent_options.append(
            _agent_option(
                "both",
                f"PC + MB 双端对比 · {desktop.token}",
                selected_value == "both",
                desktop.token,
                desktop.headers(),
                {"User-Agent": pc_render.user_agent} if pc_render else {},
                dual_badges,
                dual_uas,
                dual_cap,
                "dual",
            )
        )
        for device_agent, render_agent in ((desktop, pc_render), (mobile, mb_render)):
            cap = f"{device_agent.device_label} · 原始抓取与 JavaScript 渲染" if render_agent else f"{device_agent.device_label} · 原始 HTTP 抓取"
            agent_options.append(
                _agent_option(
                    device_agent.id,
                    f"{device_agent.device_label} · {device_agent.purpose} · {device_agent.token}",
                    selected_value == device_agent.id,
                    device_agent.token,
                    device_agent.headers(),
                    {"User-Agent": render_agent.user_agent} if render_agent else {},
                    _badges_for(p, [device_agent]),
                    _ua_entries(p, [device_agent]),
                    cap,
                    "single",
                )
            )

        if selected_value == "both":
            initial_agent = desktop
            initial_render = pc_render
            initial_badges = dual_badges
            initial_uas = dual_uas
            initial_cap = dual_cap
        else:
            initial_agent = desktop if selected_value == desktop.id else mobile
            initial_render = pc_render if initial_agent == desktop else mb_render
            initial_badges = _badges_for(p, [initial_agent])
            initial_uas = _ua_entries(p, [initial_agent])
            initial_cap = f"{initial_agent.device_label} · 原始抓取与 JavaScript 渲染" if initial_render else f"{initial_agent.device_label} · 原始 HTTP 抓取"
    else:
        selected = p.agent(token) or p.agents[0]
        initial_agent = selected
        initial_render = p.render_for(selected)
        initial_badges = _badges_for(p, [selected])
        initial_uas = _ua_entries(p, [selected])
        initial_cap = "原始抓取与 JavaScript 渲染" if initial_render else "原始 HTTP 抓取"
        for a in p.agents:
            r = p.render_for(a)
            cap = "原始抓取与 JavaScript 渲染" if r else "原始 HTTP 抓取"
            agent_options.append(
                _agent_option(
                    a.id,
                    f"{a.purpose} · {a.token}",
                    a == selected,
                    a.token,
                    a.headers(),
                    {"User-Agent": r.user_agent} if r else {},
                    _badges_for(p, [a]),
                    _ua_entries(p, [a]),
                    cap,
                    "single",
                )
            )

    sources = "".join(f'<a href="{escape(url)}" target="_blank" rel="noreferrer">{escape(label)}</a>'
                      for label, url in p.sources)
    stages = _stage("spider", "原始抓取", initial_agent.headers())
    if p.render:
        render_ua = initial_render.user_agent if initial_render else p.render.user_agent
        stages += _stage("render", "JavaScript 渲染", {"User-Agent": render_ua})
    return _template(
        "crawler-result.html",
        query=query,
        target=escape(target),
        platform_id=p.id,
        name=escape(p.name),
        category=GROUP_LABELS[p.group],
        identity=escape(p.identity),
        description=escape(p.description),
        sources=sources,
        reviewed=REVIEWED_ON,
        platforms="".join(platforms),
        agents="".join(agent_options),
        first_token=escape(initial_agent.token),
        device_badges=_render_badges_html(initial_badges),
        device_badges_hidden="" if initial_badges else "hidden",
        ua_items=_render_uas_html(initial_uas),
        capability=escape(initial_cap),
        render_hidden="" if p.render else "hidden",
        stages=stages,
    )


def crawler_page(platform: Platform | None, target: str = "", agent: str | None = None) -> str:
    query = "?" + escape(urlencode({"url": target})) if target else ""
    content = _profile(platform, target, query, agent) if platform else _catalog(query)
    title = f"{platform.name}爬虫模拟" if platform else "爬虫模拟"
    return _template("crawler.html", title=escape(title), content=content)
