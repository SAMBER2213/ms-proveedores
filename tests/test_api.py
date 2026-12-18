import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient

import main


@pytest.fixture()
def cliente(monkeypatch):
    monkeypatch.setattr(main, "crear_cliente", lambda: AsyncMongoMockClient())
    monkeypatch.setattr(main, "CLAVE_INTERNA", "")
    with TestClient(main.app) as c:
        yield c


def esperar_base(cliente):
    for _ in range(50):
        if cliente.get("/" + main.config["recurso"]).status_code == 200:
            return
    raise AssertionError("La base de datos no quedo lista")


def test_ping(cliente):
    r = cliente.get("/ping")
    assert r.status_code == 200
    assert r.json() == {"servicio": main.config["nombre"], "estado": "ok"}


def test_health_con_base(cliente):
    esperar_base(cliente)
    r = cliente.get("/health")
    assert r.status_code == 200
    assert r.json()["baseDeDatos"] == "ok"


def test_lista_trae_datos_iniciales(cliente):
    esperar_base(cliente)
    r = cliente.get("/" + main.config["recurso"])
    assert r.status_code == 200
    assert len(r.json()) == len(main.semilla)


def test_crear_y_consultar(cliente):
    esperar_base(cliente)
    recurso = "/" + main.config["recurso"]
    datos = {campo: "valor" for campo in main.config["camposRequeridos"]}
    creado = cliente.post(recurso, json=datos)
    assert creado.status_code == 201
    identificador = creado.json()["proveedor_id"]
    assert cliente.get(f"{recurso}/{identificador}").status_code == 200


def test_crear_sin_campos_obligatorios(cliente):
    esperar_base(cliente)
    r = cliente.post("/" + main.config["recurso"], json={})
    assert r.status_code == 400
    assert set(r.json()["campos"]) == set(main.config["camposRequeridos"])


def test_identificador_invalido_y_no_encontrado(cliente):
    esperar_base(cliente)
    recurso = "/" + main.config["recurso"]
    assert cliente.get(recurso + "/abc").status_code == 400
    assert cliente.get(recurso + "/000000000000000000000000").status_code == 404


def test_clave_interna(cliente, monkeypatch):
    monkeypatch.setattr(main, "CLAVE_INTERNA", "secreta")
    assert cliente.get("/ping").status_code == 200
    assert cliente.get("/" + main.config["recurso"]).status_code == 401
    assert cliente.get("/" + main.config["recurso"], headers={"x-clave-interna": "secreta"}).status_code in (200, 503)
