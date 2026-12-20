//! Prism Web: a headless server around `prism-core` (REST + WebSocket + a small web UI).
//!
//! Meant to run in Docker behind Umbrel's app proxy (which does the login).
//! Video downloads (yt-dlp) are deliberately not exposed: only http(s) and ftp(s) links.

use axum::{
    Json, Router,
    extract::{
        State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::StatusCode,
    response::{Html, IntoResponse},
    routing::{get, post},
};
use prism_core::events::CoreEvent;
use prism_core::manager::{Core, CoreOptions, NewItem, StartMode};
use serde::Deserialize;
use serde_json::{Value, json};
use std::net::SocketAddr;
use tokio::sync::broadcast::error::RecvError;

const INDEX: &str = include_str!("../web/index.html");

type Api<T> = Result<T, (StatusCode, String)>;

fn bad(e: impl std::fmt::Display) -> (StatusCode, String) {
    (StatusCode::BAD_REQUEST, e.to_string())
}

#[derive(Deserialize)]
struct AddReq {
    urls: Vec<String>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct IdsReq {
    ids: Vec<String>,
    all: bool,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct DeleteReq {
    ids: Vec<String>,
    #[serde(default)]
    delete_files: bool,
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info".into()),
        )
        .init();

    // No browser IPC, no clipboard: nothing of the desktop is wanted here.
    let core = Core::start(CoreOptions {
        ipc: false,
        clipboard: false,
        ..Default::default()
    })
    .await?;

    // Download folder and no managed-tool updates (yt-dlp is never used here).
    let mut settings = core.settings();
    if let Some(dir) = std::env::var_os("PRISM_DOWNLOAD_DIR") {
        settings.downloads.default_dir = dir.into();
    }
    settings.video.auto_update = false;
    settings.video.ytdlp_path = String::new();
    core.replace_settings(settings)?;

    let app = Router::new()
        .route("/", get(|| async { Html(INDEX) }))
        .route("/api/health", get(|| async { Json(json!({ "ok": true })) }))
        .route("/api/items", get(list).post(add))
        .route("/api/items/pause", post(pause))
        .route("/api/items/resume", post(resume))
        .route("/api/items/delete", post(delete))
        .route("/api/settings", get(get_settings).post(set_settings))
        .route("/ws", get(ws))
        .with_state(core.clone());

    let port: u16 = std::env::var("PORT").ok().and_then(|p| p.parse().ok()).unwrap_or(8080);
    let listener = tokio::net::TcpListener::bind(SocketAddr::from(([0, 0, 0, 0], port))).await?;
    tracing::info!("Prism Web on port {port}");
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;
    core.shutdown().await;
    Ok(())
}

async fn list(State(core): State<Core>) -> Json<Value> {
    let b = core.bootstrap();
    let items: Vec<_> = b.items.into_iter().filter(|i| !i.trashed).collect();
    Json(json!({ "version": b.version, "items": items }))
}

async fn add(State(core): State<Core>, Json(req): Json<AddReq>) -> Api<Json<Value>> {
    let mut entries = Vec::new();
    for raw in req.urls.iter().flat_map(|s| s.lines()) {
        let url = raw.trim();
        if url.is_empty() {
            continue;
        }
        let lower = url.to_ascii_lowercase();
        if !["http://", "https://", "ftp://", "ftps://"].iter().any(|p| lower.starts_with(p)) {
            return Err(bad(format!("Link non supportato: {url}")));
        }
        entries.push(NewItem {
            url: url.to_string(),
            ..Default::default()
        });
    }
    if entries.is_empty() {
        return Err(bad("Nessun link"));
    }
    let items = core.add_items(entries, StartMode::Now).map_err(bad)?;
    Ok(Json(json!({ "added": items.len() })))
}

fn ids_of(core: &Core, req: IdsReq) -> Vec<String> {
    if req.all {
        core.bootstrap().items.into_iter().filter(|i| !i.trashed).map(|i| i.id).collect()
    } else {
        req.ids
    }
}

async fn pause(State(core): State<Core>, Json(req): Json<IdsReq>) -> Json<Value> {
    if req.all {
        core.pause_all();
    } else {
        core.pause_items(&req.ids);
    }
    Json(json!({ "ok": true }))
}

async fn resume(State(core): State<Core>, Json(req): Json<IdsReq>) -> Json<Value> {
    if req.all {
        core.resume_all();
    } else {
        let ids = ids_of(&core, req);
        core.start_items(&ids);
    }
    Json(json!({ "ok": true }))
}

async fn delete(State(core): State<Core>, Json(req): Json<DeleteReq>) -> Api<Json<Value>> {
    core.delete_items(&req.ids, req.delete_files, true).await.map_err(bad)?;
    Ok(Json(json!({ "ok": true })))
}

async fn get_settings(State(core): State<Core>) -> Json<Value> {
    Json(serde_json::to_value(core.settings()).unwrap_or(Value::Null))
}

async fn set_settings(State(core): State<Core>, Json(patch): Json<Value>) -> Api<impl IntoResponse> {
    let s = core.update_settings(&patch).map_err(bad)?;
    Ok(Json(serde_json::to_value(s).unwrap_or(Value::Null)))
}

async fn ws(State(core): State<Core>, up: WebSocketUpgrade) -> impl IntoResponse {
    up.on_upgrade(move |socket| events(core, socket))
}

/// Forwards the list-related core events (same JSON the desktop UI receives).
async fn events(core: Core, mut socket: WebSocket) {
    let mut rx = core.subscribe();
    loop {
        tokio::select! {
            ev = rx.recv() => match ev {
                Ok(ev @ (CoreEvent::ItemsAdded(_) | CoreEvent::ItemUpdated(_)
                    | CoreEvent::ItemsRemoved(_) | CoreEvent::Progress(_))) => {
                    let Ok(text) = serde_json::to_string(&ev) else { continue };
                    if socket.send(Message::Text(text.into())).await.is_err() { break; }
                }
                Ok(_) => {}
                Err(RecvError::Lagged(_)) => {}
                Err(RecvError::Closed) => break,
            },
            msg = socket.recv() => match msg {
                Some(Ok(Message::Close(_))) | None | Some(Err(_)) => break,
                _ => {}
            },
        }
    }
}
