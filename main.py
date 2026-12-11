import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from bson import ObjectId
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient

BASE = Path(__file__).parent
config = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
semilla = json.loads((BASE / "seed.json").read_text(encoding="utf-8")) if (BASE / "seed.json").exists() else []

MONGODB_URI = os.environ.get("MONGODB_URI", f"mongodb://localhost:27017/{config['baseDeDatos']}")
CLAVE_INTERNA = os.environ.get("CLAVE_INTERNA", "")
RUTAS_LIBRES = ("/ping", "/health", "/docs", "/redoc", "/openapi.json")


def crear_cliente():
    return AsyncIOMotorClient(MONGODB_URI, serverSelectionTimeoutMS=3000)


def ahora():
    return datetime.now(timezone.utc).isoformat()


def a_json(documento):
    documento["_id"] = str(documento["_id"])
    return documento


async def conectar_y_cargar(app):
    """Espera a MongoDB y carga los datos de ejemplo solo si la coleccion esta vacia."""
    for intento in range(1, 31):
        try:
            await app.state.cliente.admin.command("ping")
            if await app.state.coleccion.count_documents({}) == 0 and semilla:
                await app.state.coleccion.insert_many([dict(d) for d in semilla])
                print(f"Datos iniciales cargados en {config['recurso']}", flush=True)
            app.state.listo = True
            return
        except Exception:
            print(f"Esperando la base de datos ({intento}/30)", flush=True)
            await asyncio.sleep(2)
    print("No se pudo conectar a la base de datos", flush=True)


@asynccontextmanager
async def ciclo_de_vida(app):
    app.state.cliente = crear_cliente()
    app.state.coleccion = app.state.cliente[config["baseDeDatos"]][config["recurso"]]
    app.state.listo = False
    tarea = asyncio.create_task(conectar_y_cargar(app))
    yield
    tarea.cancel()
    app.state.cliente.close()


from contextlib import asynccontextmanager  # noqa: E402

app = FastAPI(
    title=config["nombre"],
    description="Servicio interno: solo lo llama api-bff. Contrato completo en docs/openapi.",
    lifespan=ciclo_de_vida,
)


@app.middleware("http")
async def revisar_clave_interna(request: Request, siguiente):
    """Si se define CLAVE_INTERNA, solo se atienden peticiones que la envien (ADR-0013)."""
    if CLAVE_INTERNA and request.url.path not in RUTAS_LIBRES:
        if request.headers.get("x-clave-interna") != CLAVE_INTERNA:
            return JSONResponse({"error": "Clave interna invalida"}, status_code=401)
    return await siguiente(request)


def sin_base():
    return JSONResponse({"error": "Base de datos no disponible todavia"}, status_code=503)


@app.get("/ping")
async def ping():
    return {"servicio": config["nombre"], "estado": "ok"}


@app.get("/health")
async def health():
    try:
        await app.state.cliente.admin.command("ping")
        return {"servicio": config["nombre"], "estado": "ok", "baseDeDatos": "ok", "fecha": ahora()}
    except Exception:
        return JSONResponse(
            {"servicio": config["nombre"], "estado": "error", "baseDeDatos": "sin conexion"}, status_code=503
        )


@app.get(f"/{config['recurso']}")
async def listar():
    if not app.state.listo:
        return sin_base()
    try:
        cursor = app.state.coleccion.find({}).sort("_id", 1).limit(100)
        return [a_json(d) async for d in cursor]
    except Exception:
        return JSONResponse({"error": "Error al consultar"}, status_code=500)


@app.get(f"/{config['recurso']}/{{identificador}}")
async def ver(identificador: str):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(identificador):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    try:
        documento = await app.state.coleccion.find_one({"_id": ObjectId(identificador)})
    except Exception:
        return JSONResponse({"error": "Error al consultar"}, status_code=500)
    if documento is None:
        return JSONResponse({"error": "No encontrado"}, status_code=404)
    return a_json(documento)


@app.post(f"/{config['recurso']}", status_code=201)
async def crear(request: Request):
    if not app.state.listo:
        return sin_base()
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = None
    if not isinstance(cuerpo, dict):
        cuerpo = {}
    faltantes = [c for c in config["camposRequeridos"] if cuerpo.get(c) in (None, "")]
    if faltantes:
        return JSONResponse({"error": "Faltan campos obligatorios", "campos": faltantes}, status_code=400)
    try:
        resultado = await app.state.coleccion.insert_one(dict(cuerpo))
        cuerpo["_id"] = str(resultado.inserted_id)
        return JSONResponse(cuerpo, status_code=201)
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
