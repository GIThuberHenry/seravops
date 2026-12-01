import asyncio
import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import require_auth, require_internal_secret
from app.db import get_db
from app.models import User
from app.services import flutter_service, recipe_service

router = APIRouter(tags=["flutter"])
templates = Jinja2Templates(directory=get_settings().template_dir)

VERSION_NAME_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


class CallbackPayload(BaseModel):
    token: str
    logs: list[dict[str, Any]] = []
    status: str | None = None


class InternalFlutterTriggerRequest(BaseModel):
    company_id: int | None = None
    company_slug: str = ""
    client: str = ""
    platform: Literal["android", "ios", "both"] = "android"
    action: Literal["build_only", "build_and_publish"] = "build_only"
    track: Literal["internal", "alpha", "beta", "production"] = "internal"
    bump_version: bool = True
    version_name: str = ""
    triggered_by: str = ""
    source: str = "ss-revel"

    @field_validator("version_name")
    @classmethod
    def validate_version_name(cls, value: str) -> str:
        clean = value.strip()
        if clean and not VERSION_NAME_RE.match(clean):
            raise ValueError("version_name must match semver format like '1.2.3' or '1.2'")
        return clean


class InternalFlutterStopRequest(BaseModel):
    stopped_by: str = Field(default="ss-revel", max_length=120)


async def _build_flutter_dashboard_context(
    db: AsyncSession, user: User
) -> dict[str, Any]:
    recipe = await flutter_service.get_or_create_flutter_recipe(db)
    executions = await flutter_service.list_flutter_executions(db, recipe.id, limit=25)
    active_executions = [
        ex for ex in executions if ex["status"].value in {"pending", "running"}
    ]
    catalog, catalog_stats = flutter_service.build_enriched_catalog(executions)
    client_names = [c["folder"] for c in catalog] or flutter_service.FLUTTER_CLIENTS
    return {
        "current_user": user,
        "clients": client_names,
        "executions": executions,
        "active_executions": active_executions,
        "catalog": catalog,
        "catalog_stats": catalog_stats,
        "github_repo": get_settings().github_repo,
        "flutter_branch": get_settings().flutter_branch,
    }


@router.get("/flutter", response_class=HTMLResponse)
async def flutter_page(
    request: Request,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> HTMLResponse:
    ctx = await _build_flutter_dashboard_context(db, user)
    return templates.TemplateResponse(request, "flutter/index.html", ctx)


@router.get("/flutter/overview-partial", response_class=HTMLResponse)
async def flutter_overview_partial(
    request: Request,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> HTMLResponse:
    ctx = await _build_flutter_dashboard_context(db, user)
    return templates.TemplateResponse(request, "flutter/_overview.html", ctx)


@router.post("/flutter/catalog/refresh")
async def flutter_refresh_catalog(
    user: Annotated[User, Depends(require_auth)],
) -> RedirectResponse:
    await flutter_service.refresh_catalog_from_server2()
    return RedirectResponse("/flutter", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/flutter/runs/{execution_id}", response_class=HTMLResponse)
async def flutter_run_detail(
    execution_id: int,
    request: Request,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> HTMLResponse:
    execution = await recipe_service.get_execution(db, execution_id)
    if not execution:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found")
    pipeline = flutter_service.build_pipeline_view(execution)
    context = {
        "execution": execution,
        "pipeline": pipeline,
        "current_user": user,
        "github_repo": get_settings().github_repo,
    }
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(request, "flutter/_run_status.html", context)
    return templates.TemplateResponse(request, "flutter/run.html", context)


@router.post("/flutter/runs/{execution_id}/stop")
async def flutter_run_stop(
    execution_id: int,
    request: Request,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    redirect_to: Annotated[str, Form()] = "",
) -> RedirectResponse:
    ok = await flutter_service.stop_flutter_execution(db, execution_id, user.username)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found")
    target_url = redirect_to.strip() or f"/flutter/runs/{execution_id}"
    return RedirectResponse(target_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/api/flutter/store-status", response_class=HTMLResponse)
async def flutter_store_status(
    request: Request,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    client: Annotated[str, Query()] = "",
) -> HTMLResponse:
    recipe = await flutter_service.get_or_create_flutter_recipe(db)
    executions = await flutter_service.list_flutter_executions(db, recipe.id, limit=25)
    catalog, _ = flutter_service.build_enriched_catalog(executions)
    app_entry = next((c for c in catalog if c["folder"] == client), None)
    if not app_entry:
        return HTMLResponse(
            f"<div class='alert alert-error'>Client '{client}' not found in catalog.</div>"
        )

    bundle_id = app_entry.get("ios_bundle_id") or app_entry.get("android_app_id") or ""
    pkg_id = app_entry.get("android_app_id") or bundle_id
    play_info = flutter_service.query_google_play_live(pkg_id) if pkg_id else {"configured": False}
    asc_info = flutter_service.query_app_store_live(bundle_id) if bundle_id else {"configured": False}

    # Render a clean inline status card
    last_and = app_entry.get("last_android")
    last_ios = app_entry.get("last_ios")

    and_html = (
        f"<a href='/flutter/runs/{last_and['id']}' class='badge badge-green'>#{last_and['id']} {last_and['status']} ({last_and.get('track') or 'build'}) · {last_and['started_at']}</a>"
        if last_and
        else "<span class='muted'>No CI build triggered yet</span>"
    )
    ios_html = (
        f"<a href='/flutter/runs/{last_ios['id']}' class='badge badge-blue'>#{last_ios['id']} {last_ios['status']} ({last_ios.get('track') or 'build'}) · {last_ios['started_at']}</a>"
        if last_ios
        else "<span class='muted'>No CI build triggered yet</span>"
    )

    if play_info.get("found"):
        t_list = play_info.get("tracks") or []
        t_rows = []
        for t in t_list:
            b_cls = "badge-green" if t["track"] == "production" else "badge-blue"
            vc_str = ", ".join(
                f"code {vc} (#{b})" for vc, b in zip(t["version_codes"], t["builds"])
            )
            deliv = t.get("delivery_badge")
            if deliv == "LIVE_ON_STORE":
                deliv_pill = "<span class='badge badge-green'>🟢 LIVE ON PLAY STORE</span>"
            elif deliv == "IN_REVIEW":
                deliv_pill = "<span class='badge badge-yellow'>⏳ IN GOOGLE PLAY REVIEW</span>"
            else:
                deliv_pill = f"<span class='badge'>{t['status']}</span>"
            t_rows.append(
                f"<div style='display:flex; align-items:center; gap:8px; flex-wrap:wrap;'>"
                f"<span class='badge {b_cls}' style='min-width:95px; justify-content:center;'>{t['track']}</span>"
                f"<strong>{t['name'] or 'Release'}</strong>"
                f"<span class='mono muted text-xs'>({vc_str})</span>"
                f"{deliv_pill}"
                f"</div>"
            )
        pub_ver = play_info.get("public_version")
        pub_pill = (
            f"<span class='badge badge-green'>Public Store: v{pub_ver}</span>"
            if pub_ver
            else f"<span class='badge mono'>{play_info.get('package_name')}</span>"
        )
        t_html = "".join(t_rows) if t_rows else "<span class='muted'>No active track releases</span>"
        play_html = f"""
        <div style="margin-top:4px; padding:14px 16px; background:var(--surface-2); border:1px solid var(--border); border-radius:var(--radius-sm); display:grid; gap:10px; font-size:.84rem;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <div>🤖 <strong>Google Play Console Live Tracks</strong></div>
            {pub_pill}
          </div>
          <div style="display:grid; gap:7px;">
            {t_html}
          </div>
        </div>
        """
    elif play_info.get("configured"):
        p_msg = play_info.get("message") or play_info.get("error") or "Not found on Google Play"
        play_html = f"<div class='alert' style='margin-top:4px; background:var(--surface-2); border:1px solid var(--border); font-size:.82rem;'>🤖 <strong>Google Play Console:</strong> {p_msg}</div>"
    else:
        play_html = ""

    if asc_info.get("found"):
        vers = asc_info.get("versions") or []
        blds = asc_info.get("builds") or []
        v_badges = []
        for v in vers:
            st = v.get("state") or ""
            if st == "READY_FOR_SALE":
                v_badges.append(f"<span class='badge badge-green'>🟢 v{v['version_string']} · LIVE ON APP STORE</span>")
            elif "REVIEW" in st:
                v_badges.append(f"<span class='badge badge-yellow'>⏳ v{v['version_string']} · {st}</span>")
            else:
                v_badges.append(f"<span class='badge badge-blue'>v{v['version_string']} · {st}</span>")
        v_str = " ".join(v_badges) if v_badges else "<span class='muted'>None</span>"
        b_str = (
            " ".join(
                f"<span class='badge badge-blue'>#{b['version']} · {b['state']} ({b['uploaded_at']})</span>"
                for b in blds[:3]
            )
            if blds
            else "<span class='muted'>None</span>"
        )
        asc_html = f"""
        <div style="margin-top:14px; padding:14px 16px; background:var(--surface-2); border:1px solid var(--border); border-radius:var(--radius-sm); display:grid; gap:10px; font-size:.84rem;">
          <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px;">
            <div>🍏 <strong>App Store Connect Live Status</strong> · <span style="color:var(--text);">{asc_info.get('name')}</span></div>
            <span class="badge mono">{asc_info.get('bundle_id')} · ID {asc_info.get('app_id')}</span>
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <span class="muted" style="min-width:125px;">📦 Store Versions:</span>
            {v_str}
          </div>
          <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
            <span class="muted" style="min-width:125px;">✈️ TestFlight Builds:</span>
            {b_str}
          </div>
        </div>
        """
    elif asc_info.get("configured"):
        msg = asc_info.get("message") or asc_info.get("error") or "Not found on App Store Connect"
        asc_html = f"<div class='alert' style='margin-top:12px; background:var(--surface-2); border:1px solid var(--border); font-size:.82rem;'>🍏 <strong>App Store Connect:</strong> {msg}</div>"
    else:
        asc_html = "<div class='alert' style='margin-top:12px; background:var(--surface-2); border:1px solid var(--border); font-size:.82rem;'>🍏 <strong>App Store Connect:</strong> Live query ready when ASC_KEY_P8 is configured.</div>"

    html = f"""
    <div style="display:grid; gap:14px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; padding:12px 16px; background:var(--surface-2); border:1px solid var(--border); border-radius:var(--radius-sm);">
        <div>
          <div style="font-size:1.02rem; font-weight:700; color:var(--text);">{app_entry['folder']}</div>
          <div class="muted text-xs" style="margin-top:2px;">Company: <strong style="color:var(--text);">{app_entry.get('company_name') or 'N/A'}</strong> · Domain: <code>{app_entry.get('company_slug') or 'no-slug'}.shiftsoft.org</code></div>
        </div>
        <span class="badge badge-blue">Company ID #{app_entry.get('company_id') or '?'}</span>
      </div>

      <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(250px, 1fr)); gap:12px; font-size:.84rem;">
        <div style="padding:14px 16px; background:var(--surface-2); border:1px solid var(--border); border-radius:var(--radius-sm); display:grid; gap:7px;">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <strong>🤖 Android Config</strong>
            {'<span class="badge badge-green">✓ Ready</span>' if app_entry.get('android_ready') else '<span class="badge badge-red">⚠ Incomplete</span>'}
          </div>
          <div><span class="muted">Package:</span> <code class="mono">{app_entry.get('android_app_id') or 'N/A'}</code></div>
          <div><span class="muted">Version:</span> <strong class="mono">v{app_entry.get('android_version_name') or '?'}</strong> <span class="muted">(build {app_entry.get('android_build_num') or '?'} · code {app_entry.get('android_version_code') or '?'})</span></div>
          <div><span class="muted">Signing:</span> {'✅ Keystore' if app_entry.get('has_keystore') else '❌ Missing Keystore'} · {'✅ Firebase JSON' if app_entry.get('has_google_services') else '❌ Missing JSON'}</div>
          <div style="padding-top:4px; border-top:1px solid var(--border);"><span class="muted">Last CI:</span> {and_html}</div>
        </div>

        <div style="padding:14px 16px; background:var(--surface-2); border:1px solid var(--border); border-radius:var(--radius-sm); display:grid; gap:7px;">
          <div style="display:flex; justify-content:space-between; align-items:center;">
            <strong>🍎 iOS Config</strong>
            {'<span class="badge badge-green">✓ Ready</span>' if app_entry.get('ios_ready') else '<span class="badge badge-yellow">⚠ Incomplete</span>'}
          </div>
          <div><span class="muted">Bundle ID:</span> <code class="mono">{app_entry.get('ios_bundle_id') or 'N/A'}</code></div>
          <div><span class="muted">Version:</span> <strong class="mono">v{app_entry.get('ios_version_name') or '?'}</strong> <span class="muted">(build {app_entry.get('ios_build_num') or '?'} · Team {app_entry.get('ios_team_id') or '?'})</span></div>
          <div><span class="muted">Xcode:</span> {'✅ Runner.xcodeproj' if app_entry.get('ios_ready') else '❌ Missing'} · {'✅ GoogleService-Info.plist' if app_entry.get('has_ios_plist') else '❌ Missing Plist'}</div>
          <div style="padding-top:4px; border-top:1px solid var(--border);"><span class="muted">Last CI:</span> {ios_html}</div>
        </div>
      </div>
      {play_html}
      {asc_html}
    </div>
    """
    return HTMLResponse(html)


@router.post("/flutter/trigger")
async def flutter_trigger(
    background_tasks: BackgroundTasks,
    user: Annotated[User, Depends(require_auth)],
    db: Annotated[AsyncSession, Depends(get_db)],
    client: Annotated[str, Form()] = "001. ShiftMMS",
    platform: Annotated[str, Form()] = "android",
    action: Annotated[str, Form()] = "build_only",
    track: Annotated[str, Form()] = "internal",
    bump_version: Annotated[str, Form()] = "false",
    version_name: Annotated[str, Form()] = "",
) -> RedirectResponse:
    execution = await flutter_service.create_flutter_execution(db, user)
    background_tasks.add_task(
        flutter_service.run_flutter_trigger,
        execution.id,
        client.strip(),
        platform.strip(),
        action.strip(),
        track.strip(),
        bump_version.lower() in {"true", "1", "yes", "on"},
        version_name.strip(),
    )
    return RedirectResponse(
        f"/flutter/runs/{execution.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/api/flutter/executions/{execution_id}/callback")
async def flutter_execution_callback(
    execution_id: int,
    payload: CallbackPayload,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    if not flutter_service.verify_callback_token(execution_id, payload.token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Invalid callback token"
        )
    ok = await flutter_service.append_callback_logs(
        db, execution_id, payload.logs, payload.status
    )
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found"
        )
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Machine-to-Machine JSON API (v1) — authenticated via X-Internal-Secret
# Used by ss-revel and other internal Shiftsoft services
# ---------------------------------------------------------------------------


def _serialize_execution_summary(ex: dict[str, Any], app_url: str) -> dict[str, Any]:
    meta = ex.get("meta") or {}
    pipe = ex.get("pipeline") or {}
    started_at = ex.get("started_at")
    finished_at = ex.get("finished_at")
    return {
        "execution_id": ex["id"],
        "status": ex["status"].value,
        "client": meta.get("client") or pipe.get("client") or "",
        "platform": meta.get("platform") or pipe.get("platform") or "",
        "action": meta.get("action") or pipe.get("action") or "",
        "track": meta.get("track") or pipe.get("track") or "",
        "bump_version": bool(meta.get("bump_version", False)),
        "source": meta.get("source") or "",
        "triggered_by": meta.get("triggered_by") or "",
        "version_name": pipe.get("version_name") or "",
        "version_code": pipe.get("version_code") or "",
        "progress_pct": pipe.get("progress_pct", 0),
        "current_step_title": pipe.get("current_step_title") or "",
        "summary_message": pipe.get("summary_message") or "",
        "github_run_url": pipe.get("github_run_url") or "",
        "duration": pipe.get("duration") or "",
        "started_at": started_at.isoformat() if started_at else None,
        "finished_at": finished_at.isoformat() if finished_at else None,
        "seravops_url": f"{app_url.rstrip('/')}/flutter/runs/{ex['id']}",
    }


@router.get(
    "/api/v1/flutter/clients",
    dependencies=[Depends(require_internal_secret)],
)
async def internal_list_flutter_clients(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    settings = get_settings()
    recipe = await flutter_service.get_or_create_flutter_recipe(db)
    executions = await flutter_service.list_flutter_executions(db, recipe.id, limit=50)
    catalog, stats = flutter_service.build_enriched_catalog(executions)
    return JSONResponse(
        {
            "branch": settings.flutter_branch,
            "github_repo": settings.github_repo,
            "stats": stats,
            "clients": catalog,
        }
    )


@router.get(
    "/api/v1/flutter/clients/{identifier}/status",
    dependencies=[Depends(require_internal_secret)],
)
async def internal_flutter_client_status(
    identifier: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    include_store_status: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> JSONResponse:
    settings = get_settings()
    app_entry = flutter_service.resolve_catalog_entry(identifier=identifier)
    if not app_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Flutter client not found for identifier '{identifier}'",
        )

    folder = app_entry["folder"]
    recipe = await flutter_service.get_or_create_flutter_recipe(db)
    all_executions = await flutter_service.list_flutter_executions(db, recipe.id, limit=100)
    client_execs = [
        _serialize_execution_summary(ex, settings.app_url)
        for ex in all_executions
        if str((ex.get("meta") or {}).get("client") or "").strip() == folder
    ]
    active_execs = [
        ex for ex in client_execs if ex["status"] in {"pending", "running"}
    ]

    play_info: dict[str, Any] = {"configured": False, "skipped": True}
    asc_info: dict[str, Any] = {"configured": False, "skipped": True}
    if include_store_status:
        pkg_id = app_entry.get("android_app_id") or app_entry.get("ios_bundle_id") or ""
        bundle_id = app_entry.get("ios_bundle_id") or app_entry.get("android_app_id") or ""
        play_task = (
            asyncio.to_thread(flutter_service.query_google_play_live, pkg_id)
            if pkg_id
            else asyncio.sleep(0, result={"configured": False})
        )
        asc_task = (
            asyncio.to_thread(flutter_service.query_app_store_live, bundle_id)
            if bundle_id
            else asyncio.sleep(0, result={"configured": False})
        )
        play_info, asc_info = await asyncio.gather(play_task, asc_task)

    return JSONResponse(
        {
            "client": app_entry,
            "branch": settings.flutter_branch,
            "github_repo": settings.github_repo,
            "active_execution": active_execs[0] if active_execs else None,
            "active_executions": active_execs,
            "recent_executions": client_execs[:limit],
            "google_play": play_info,
            "app_store": asc_info,
        }
    )


@router.post(
    "/api/v1/flutter/trigger",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_internal_secret)],
)
async def internal_flutter_trigger(
    payload: InternalFlutterTriggerRequest,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    if payload.company_id is None and not payload.company_slug.strip() and not payload.client.strip():
        raise HTTPException(
            status_code=422,
            detail="Provide at least one of company_id, company_slug, or client",
        )

    app_entry = flutter_service.resolve_catalog_entry(
        company_id=payload.company_id,
        company_slug=payload.company_slug,
        client=payload.client,
    )
    if not app_entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Matching Flutter client not found in catalog (try refreshing catalog first)",
        )

    client_folder = app_entry["folder"]
    if payload.platform in {"android", "both"} and not app_entry.get("android_ready"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Android build config is incomplete for '{client_folder}' (missing applicationId or keystore)",
        )
    if payload.platform in {"ios", "both"} and not app_entry.get("ios_ready"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"iOS build config is incomplete for '{client_folder}' (missing bundle ID or Runner.xcodeproj)",
        )

    recipe = await flutter_service.get_or_create_flutter_recipe(db)
    active = await flutter_service.find_active_execution_for_client(
        db, recipe.id, client_folder, payload.platform
    )
    if active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"A {active['platform']} build for '{client_folder}' is already {active['status']} (execution #{active['execution_id']})",
                "active_execution_id": active["execution_id"],
                "active_execution": active,
            },
        )

    settings = get_settings()
    trigger_user = await flutter_service.get_or_create_system_trigger_user(db)
    clean_source = payload.source.strip() or "ss-revel"
    clean_triggered_by = payload.triggered_by.strip()
    meta_msg = flutter_service.format_trigger_meta_message(
        client=client_folder,
        platform=payload.platform,
        action=payload.action,
        track=payload.track,
        bump_version=payload.bump_version,
        source=clean_source,
        triggered_by=clean_triggered_by,
    )
    execution = await flutter_service.create_flutter_execution(
        db, trigger_user, initial_meta_message=meta_msg
    )

    background_tasks.add_task(
        flutter_service.run_flutter_trigger,
        execution.id,
        client_folder,
        payload.platform,
        payload.action,
        payload.track,
        payload.bump_version,
        payload.version_name,
        source=clean_source,
        triggered_by=clean_triggered_by,
        skip_initial_meta_log=True,
    )

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "execution_id": execution.id,
            "status": execution.status.value,
            "client": client_folder,
            "company_id": app_entry.get("company_id"),
            "company_slug": app_entry.get("company_slug") or "",
            "platform": payload.platform,
            "action": payload.action,
            "track": payload.track,
            "bump_version": payload.bump_version,
            "version_name": payload.version_name,
            "branch": settings.flutter_branch,
            "source": clean_source,
            "triggered_by": clean_triggered_by,
            "seravops_url": f"{settings.app_url.rstrip('/')}/flutter/runs/{execution.id}",
            "status_url": f"/api/v1/flutter/executions/{execution.id}",
        },
    )


@router.get(
    "/api/v1/flutter/executions/{execution_id}",
    dependencies=[Depends(require_internal_secret)],
)
async def internal_flutter_execution_detail(
    execution_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    limit_logs: Annotated[int, Query(ge=1, le=500)] = 100,
) -> JSONResponse:
    execution = await recipe_service.get_execution(db, execution_id)
    if not execution:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found"
        )
    settings = get_settings()
    pipeline = flutter_service.build_pipeline_view(execution)
    logs_tail = execution.logs[-limit_logs:] if execution.logs else []
    return JSONResponse(
        {
            "execution_id": execution.id,
            "status": execution.status.value,
            "started_at": execution.started_at.isoformat() if execution.started_at else None,
            "finished_at": execution.finished_at.isoformat() if execution.finished_at else None,
            "created_at": execution.created_at.isoformat() if execution.created_at else None,
            "seravops_url": f"{settings.app_url.rstrip('/')}/flutter/runs/{execution.id}",
            "pipeline": pipeline,
            "logs": [
                {
                    "id": log.id,
                    "stream": log.stream.value,
                    "message": log.message,
                    "exit_code": log.exit_code,
                    "created_at": log.created_at.isoformat() if log.created_at else None,
                }
                for log in logs_tail
            ],
        }
    )


@router.post(
    "/api/v1/flutter/executions/{execution_id}/stop",
    dependencies=[Depends(require_internal_secret)],
)
async def internal_flutter_execution_stop(
    execution_id: int,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: InternalFlutterStopRequest | None = None,
) -> JSONResponse:
    stopped_by = (payload.stopped_by.strip() if payload else "") or "ss-revel"
    ok = await flutter_service.stop_flutter_execution(db, execution_id, stopped_by)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found"
        )
    return JSONResponse(
        {
            "ok": True,
            "execution_id": execution_id,
            "status": "failed",
            "stopped_by": stopped_by,
        }
    )


@router.post(
    "/api/v1/flutter/catalog/refresh",
    dependencies=[Depends(require_internal_secret)],
)
async def internal_flutter_catalog_refresh() -> JSONResponse:
    count = await flutter_service.refresh_catalog_from_server2()
    return JSONResponse({"ok": True, "count": count})
