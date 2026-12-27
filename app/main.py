import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import auth, metadata, store
from .api import router
from .paths import STATIC_DIR

CLEANUP_INTERVAL_SECONDS = 24 * 3600


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.purge_history()
    store.mark_interrupted_run_logs()
    raw_odbc = store.get_setting("odbc") or {}
    try:
        metadata.migrate_legacy_source(raw_odbc.get("server", ""), raw_odbc.get("database", ""))
    except Exception:
        pass

    async def daily_cleanup():
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            try:
                store.purge_history()
            except Exception:
                pass

    task = asyncio.create_task(daily_cleanup())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title="K3Cloud 报表助手",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)

app.include_router(router, prefix="/api")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.middleware("http")
async def no_cache_frontend(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


store.init_db()
_bootstrap = auth.bootstrap_admin()
if _bootstrap:
    print("=" * 60)
    print("首次启动已创建默认管理员账号：")
    print(f"  用户名：{_bootstrap['username']}")
    print(f"  密码：  {_bootstrap['password']}")
    print("请登录后尽快在右上角「修改密码」中修改。")
    print("=" * 60)
