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
    documento["proveedor_id"] = str(documento.pop("_id"))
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
async def listar(especialidad: str = None, activo: bool = None, pagina: int = 1, limite: int = 20):
    if not app.state.listo:
        return sin_base()
    if pagina < 1 or not 1 <= limite <= 100:
        return JSONResponse({"error": "Parametros de paginacion invalidos"}, status_code=400)
    filtro = {}
    if especialidad:
        filtro["especialidad"] = especialidad
    if activo is not None:
        filtro["activo"] = activo
    try:
        cursor = app.state.coleccion.find(filtro).sort("_id", 1).skip((pagina - 1) * limite).limit(limite)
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
        if documento is None:
            return JSONResponse({"error": "No encontrado"}, status_code=404)
        ficha = a_json(documento)
        ficha.setdefault("calificaciones", [])
        ordenes = app.state.cliente[config["baseDeDatos"]]["ordenes_servicio"]
        ficha["ordenes_servicio"] = []
        async for orden in ordenes.find({"proveedor_id": ficha["proveedor_id"]}).sort("_id", 1):
            orden["orden_id"] = str(orden.pop("_id"))
            ficha["ordenes_servicio"].append(orden)
        return ficha
    except Exception:
        return JSONResponse({"error": "Error al consultar"}, status_code=500)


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
    if cuerpo.get("correo") not in (None, "") and "@" not in str(cuerpo["correo"]):
        return JSONResponse({"error": "Correo invalido", "campos": ["correo"]}, status_code=400)
    nuevo = {c: cuerpo[c] for c in ("nombre", "especialidad", "telefono", "correo") if cuerpo.get(c) not in (None, "")}
    nuevo["activo"] = True
    try:
        resultado = await app.state.coleccion.insert_one(nuevo)
        nuevo["_id"] = resultado.inserted_id
        return JSONResponse(a_json(nuevo), status_code=201)
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)


@app.put(f"/{config['recurso']}/{{identificador}}")
async def editar(identificador: str, request: Request):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(identificador):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = None
    if not isinstance(cuerpo, dict):
        cuerpo = {}
    permitidos = ("nombre", "especialidad", "telefono", "correo", "activo")
    cambios = {c: v for c, v in cuerpo.items() if c in permitidos}
    if not cambios or any(v in (None, "") for v in cambios.values()):
        return JSONResponse({"error": "Datos invalidos o faltantes"}, status_code=400)
    try:
        filtro = {"_id": ObjectId(identificador)}
        await app.state.coleccion.update_one(filtro, {"$set": cambios})
        documento = await app.state.coleccion.find_one(filtro)
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
    if documento is None:
        return JSONResponse({"error": "No encontrado"}, status_code=404)
    return a_json(documento)


@app.post(f"/{config['recurso']}/{{identificador}}/calificaciones", status_code=201)
async def calificar(identificador: str, request: Request):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(identificador):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = None
    if not isinstance(cuerpo, dict):
        cuerpo = {}
    criterios = ("calidad_trabajo", "cumplimiento_tiempos", "respeto_presupuesto")
    invalidos = [c for c in criterios if type(cuerpo.get(c)) is not int or not 1 <= cuerpo[c] <= 5]
    if invalidos:
        return JSONResponse({"error": "Las notas deben ser enteros de 1 a 5", "campos": invalidos}, status_code=400)
    calificacion = {c: cuerpo[c] for c in criterios}
    for campo in ("orden_id", "comentario"):
        if isinstance(cuerpo.get(campo), str):
            calificacion[campo] = cuerpo[campo]
    calificacion["calificacion_id"] = str(ObjectId())
    calificacion["fecha"] = ahora()
    try:
        filtro = {"_id": ObjectId(identificador)}
        await app.state.coleccion.update_one(filtro, {"$push": {"calificaciones": calificacion}})
        documento = await app.state.coleccion.find_one(filtro)
        if documento is None:
            return JSONResponse({"error": "No encontrado"}, status_code=404)
        notas = [n[c] for n in documento["calificaciones"] for c in criterios]
        promedio = round(sum(notas) / len(notas), 2)
        await app.state.coleccion.update_one(filtro, {"$set": {"calificacion_promedio": promedio}})
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
    return {"calificacion_id": calificacion["calificacion_id"], "calificacion_promedio": promedio}



from datetime import date  # noqa: E402
from fastapi import File, Form, UploadFile  # noqa: E402


@app.post(f"/{config['recurso']}/{{identificador}}/documentos", status_code=201)
async def cargar_documento(
    identificador: str,
    tipo_documento: str = Form(""),
    fecha_vencimiento: str = Form(""),
    archivo: UploadFile = File(None),
):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(identificador):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    invalidos = []
    if tipo_documento not in ("ARL", "EPS"):
        invalidos.append("tipo_documento")
    try:
        fecha_vencimiento = date.fromisoformat(fecha_vencimiento).isoformat()
    except ValueError:
        invalidos.append("fecha_vencimiento")
    contenido = await archivo.read() if archivo else b""
    if not contenido or len(contenido) > 5 * 1024 * 1024:
        invalidos.append("archivo")
    if invalidos:
        return JSONResponse({"error": "Datos invalidos o faltantes", "campos": invalidos}, status_code=400)
    documento_id = ObjectId()
    documento = {
        "documento_id": str(documento_id),
        "tipo_documento": tipo_documento,
        "fecha_vencimiento": fecha_vencimiento,
        "nombre_archivo": archivo.filename,
        "vigente": fecha_vencimiento >= date.today().isoformat(),
    }
    try:
        filtro = {"_id": ObjectId(identificador)}
        proveedor = await app.state.coleccion.find_one(filtro)
        if proveedor is None:
            return JSONResponse({"error": "No encontrado"}, status_code=404)
        archivos = app.state.cliente[config["baseDeDatos"]]["archivos"]
        await archivos.insert_one({"_id": documento_id, "contenido": contenido})
        documentos = proveedor.get("documentos", [])
        for anterior in documentos:
            if anterior["tipo_documento"] == tipo_documento:
                anterior["vigente"] = False
        documentos.append(documento)
        await app.state.coleccion.update_one(filtro, {"$set": {"documentos": documentos}})
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
    return documento


@app.get(f"/{config['recurso']}/{{identificador}}/documentos/vigencia")
async def vigencia(identificador: str):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(identificador):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    try:
        proveedor = await app.state.coleccion.find_one({"_id": ObjectId(identificador)})
    except Exception:
        return JSONResponse({"error": "Error al consultar"}, status_code=500)
    if proveedor is None:
        return JSONResponse({"error": "No encontrado"}, status_code=404)
    hoy = date.today().isoformat()
    documentos = [
        {**d, "vigente": d["vigente"] and d["fecha_vencimiento"] >= hoy}
        for d in proveedor.get("documentos", [])
    ]
    al_dia = {d["tipo_documento"] for d in documentos if d["vigente"]}
    return {"documentos": documentos, "apto_para_orden": {"ARL", "EPS"} <= al_dia}

def orden_a_json(orden):
    orden["orden_id"] = str(orden.pop("_id"))
    return orden


@app.post("/ordenes-servicio", status_code=201)
async def generar_orden(request: Request):
    if not app.state.listo:
        return sin_base()
    try:
        cuerpo = await request.json()
    except Exception:
        cuerpo = None
    if not isinstance(cuerpo, dict):
        cuerpo = {}
    invalidos = []
    proveedor_id = cuerpo.get("proveedor_id")
    if not isinstance(proveedor_id, str) or not ObjectId.is_valid(proveedor_id):
        invalidos.append("proveedor_id")
    tareas = cuerpo.get("tareas")
    if not isinstance(tareas, list) or not tareas or any(not isinstance(t, str) or not t.strip() for t in tareas):
        invalidos.append("tareas")
    incidencia_id = cuerpo.get("incidencia_id")
    if incidencia_id is not None and not isinstance(incidencia_id, str):
        invalidos.append("incidencia_id")
    fecha_programada = cuerpo.get("fecha_programada")
    if fecha_programada is not None:
        try:
            date.fromisoformat(fecha_programada)
        except (TypeError, ValueError):
            invalidos.append("fecha_programada")
    if invalidos:
        return JSONResponse({"error": "Datos invalidos o faltantes", "campos": invalidos}, status_code=400)
    try:
        proveedor = await app.state.coleccion.find_one({"_id": ObjectId(proveedor_id)})
        if proveedor is None:
            return JSONResponse({"error": "El proveedor no existe", "campos": ["proveedor_id"]}, status_code=400)
        hoy = date.today().isoformat()
        al_dia = {
            d["tipo_documento"]
            for d in proveedor.get("documentos", [])
            if d["vigente"] and d["fecha_vencimiento"] >= hoy
        }
        if not {"ARL", "EPS"} <= al_dia:
            return JSONResponse({"error": "El proveedor no tiene ARL y EPS vigentes"}, status_code=422)
        momento = ahora()
        orden = {
            "proveedor_id": proveedor_id,
            "incidencia_id": incidencia_id,
            "tareas": [t.strip() for t in tareas],
            "fecha_emision": momento,
            "fecha_programada": fecha_programada,
            "estado": "Vigente",
            "bitacora": [{"estado": "Vigente", "fecha": momento}],
        }
        ordenes = app.state.cliente[config["baseDeDatos"]]["ordenes_servicio"]
        resultado = await ordenes.insert_one(orden)
        orden["_id"] = resultado.inserted_id
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
    return orden_a_json(orden)


@app.get("/ordenes-servicio")
async def consultar_ordenes(
    proveedor_id: str = None,
    incidencia_id: str = None,
    fecha_desde: str = None,
    fecha_hasta: str = None,
    pagina: int = 1,
    limite: int = 20,
):
    if not app.state.listo:
        return sin_base()
    if pagina < 1 or not 1 <= limite <= 100:
        return JSONResponse({"error": "Parametros de paginacion invalidos"}, status_code=400)
    filtro = {}
    if proveedor_id:
        filtro["proveedor_id"] = proveedor_id
    if incidencia_id:
        filtro["incidencia_id"] = incidencia_id
    try:
        rango = {}
        if fecha_desde:
            rango["$gte"] = date.fromisoformat(fecha_desde).isoformat()
        if fecha_hasta:
            rango["$lte"] = date.fromisoformat(fecha_hasta).isoformat() + "T23:59:59.999999+00:00"
    except ValueError:
        return JSONResponse({"error": "Fecha invalida, use AAAA-MM-DD"}, status_code=400)
    if rango:
        filtro["fecha_emision"] = rango
    try:
        ordenes = app.state.cliente[config["baseDeDatos"]]["ordenes_servicio"]
        cursor = ordenes.find(filtro).sort("_id", 1).skip((pagina - 1) * limite).limit(limite)
        return [orden_a_json(o) async for o in cursor]
    except Exception:
        return JSONResponse({"error": "Error al consultar"}, status_code=500)


@app.put("/ordenes-servicio/{orden_id}/cancelacion")
async def cancelar_orden(orden_id: str):
    if not app.state.listo:
        return sin_base()
    if not ObjectId.is_valid(orden_id):
        return JSONResponse({"error": "Identificador invalido"}, status_code=400)
    try:
        ordenes = app.state.cliente[config["baseDeDatos"]]["ordenes_servicio"]
        filtro = {"_id": ObjectId(orden_id)}
        orden = await ordenes.find_one(filtro)
        if orden is None:
            return JSONResponse({"error": "No encontrado"}, status_code=404)
        if orden["estado"] != "Cancelada":
            momento = ahora()
            await ordenes.update_one(
                filtro,
                {"$set": {"estado": "Cancelada", "fecha_cancelacion": momento},
                 "$push": {"bitacora": {"estado": "Cancelada", "fecha": momento}}},
            )
            orden = await ordenes.find_one(filtro)
    except Exception:
        return JSONResponse({"error": "Error al guardar"}, status_code=500)
    return orden_a_json(orden)
