"""
Pruebas Automatizadas del Ensayo Operativo Integral CDRL (Hito M12 - Semana 12)
CDRL - Centralized Data Repository

Cubre los 4 casos exigidos para la entrega M12 (Semana 12):
1. Caso Normal: Ejecución integral del ensayo operativo (salud SQL/NoSQL, carga sintética,
   paginación p50/p95, recuperación tras pérdida, rollback v2->v1->v2, RBAC/auditoría)
   y generación del artefacto machine-readable `artifacts/m12_operational_drill.json`.
2. Caso Límite 1: Paginación estable ante inserción concurrente intermedia + recuperación
   doblemente idempotente + ciclo completo de rollback v2->v1->v2 sin pérdida de datos.
3. Caso Límite 2: Ráfaga de intentos denegados justo por debajo y en el límite exacto
   de `ABUSE_THRESHOLD` con secretos profundamente anidados (enmascaramiento y remediación).
4. Fallo Declarado: Rechazo explícito con excepciones esperadas ante violaciones RBAC
   (`PermissionError`), parámetros inválidos de paginación (`ValueError`), esquema
   corrupto (`WriteError`) y fixture de recuperación inexistente (`FileNotFoundError`).
"""

import copy
import json
import pytest
from pathlib import Path
from bson import ObjectId
from pymongo import ASCENDING
from pymongo.errors import WriteError

from src.m06_recovery import recuperar_desde_fixture
from src.m07_migration import (
    evolucionar_esquema_v2,
    migrar_documentos_v2,
    revertir_migracion_v1,
)
from src.m08_pagination import paginate_by_cursor, setup_indexes
from src.m09_security import (
    get_db,
    check_permission,
    audit_event,
    evaluate_and_remediate_if_needed,
)
from src.m12_operational_drill import (
    execute_operational_drill,
    load_drill_fixture,
)


@pytest.fixture(scope="module")
def db_conn():
    """Provee la conexión MongoDB y asegura validador v2 e índices base."""
    db = get_db()
    evolucionar_esquema_v2(db)
    setup_indexes(db, "eventos_operativos")
    yield db


@pytest.fixture(autouse=True)
def cleanup_m12_test_records(db_conn):
    """Limpia registros sintéticos específicos de prueba antes y después de cada test."""
    test_actor_regex = {"$regex": "^test_m12_"}
    test_event_regex = {"$regex": "^test_m12_"}
    db_conn["audit_logs"].delete_many({"actor": test_actor_regex})
    db_conn["audit_log"].delete_many({"actor": test_actor_regex})
    db_conn["user_profiles"].delete_many({"actor": test_actor_regex})
    db_conn["eventos_operativos"].delete_many({"eventId": test_event_regex})
    db_conn["test_m12_concurrent_col"].delete_many({})

    yield

    db_conn["audit_logs"].delete_many({"actor": test_actor_regex})
    db_conn["audit_log"].delete_many({"actor": test_actor_regex})
    db_conn["user_profiles"].delete_many({"actor": test_actor_regex})
    db_conn["eventos_operativos"].delete_many({"eventId": test_event_regex})
    db_conn["test_m12_concurrent_col"].delete_many({})


# ==============================================================================
# 1. CASO NORMAL: Ensayo Operativo Integral y Reporte Machine-Readable
# ==============================================================================

def test_caso_normal_ensayo_operativo_integrado():
    """
    CASO NORMAL:
    Ejecuta el ensayo operativo completo de CDRL y valida que todos los subsistemas
    (PostgreSQL, MongoDB, carga/paginación p50/p95, recuperación, rollback y seguridad)
    finalicen en estado PASSED generando el reporte machine-readable en artifacts/.
    """
    output_path = "artifacts/m12_operational_drill.json"
    report = execute_operational_drill(
        output_path=output_path,
        docs_count=120,
        iterations=25,
        page_size=20,
    )

    assert report["overall_status"] == "PASSED"
    assert report["health"]["postgres"]["status"] == "OK"
    assert report["health"]["mongodb"]["status"] == "OK"

    # Validar métricas de carga y percentiles p50 / p95
    load_m = report["load_metrics"]
    assert load_m["cursor_pagination"]["sample_size"] == 25
    assert load_m["cursor_pagination"]["p50_ms"] > 0
    assert load_m["cursor_pagination"]["p95_ms"] > 0
    assert load_m["offset_pagination"]["p95_ms"] > 0
    assert load_m["sequential_traversal"]["duplicate_detected"] is False

    # Validar recuperación ante pérdida controlada y rollback de esquema
    loss_m = report["fault_and_recovery"]["data_loss_drill"]
    assert loss_m["deleted_count"] >= 1
    assert loss_m["data_loss_remaining"] == 0
    assert loss_m["idempotent_recovery_verified"] is True
    assert loss_m["rto_ms"] >= 0

    rb_m = report["fault_and_recovery"]["schema_rollback_drill"]
    assert rb_m["zero_data_loss_on_rollback"] is True
    assert rb_m["v2_metadata_removed_verified"] is True
    assert rb_m["remigration_second_pass_matched"] == 0

    # Validar seguridad, enmascaramiento y remediación
    sec_m = report["security_audit"]
    assert sec_m["authorized_operations_passed"] == sec_m["authorized_operations_checked"]
    assert sec_m["secret_masking"]["memory_unmutated"] is True
    assert sec_m["secret_masking"]["plaintext_secrets_leaked"] is False
    assert sec_m["abuse_remediation"]["actor_blocked_in_db"] is True
    assert sec_m["abuse_remediation"]["alert_logged_in_audit"] is True

    # Validar comunicación explícita de límites y persistencia machine-readable
    assert len(report["known_limits"]) >= 4
    artifact = Path(output_path)
    assert artifact.exists()
    parsed = json.loads(artifact.read_text(encoding="utf-8"))
    assert parsed["overall_status"] == "PASSED"
    assert parsed["milestone"] == "m12-ensayo-operativo"
    assert parsed["semana"] == 12


# ==============================================================================
# 2. CASOS LÍMITE (2 Casos Exigidos)
# ==============================================================================

def test_caso_limite_1_carga_concurrente_recuperacion_y_rollback_idempotente(db_conn):
    """
    CASO LÍMITE 1:
    Verifica simultáneamente dos fronteras de integridad de datos:
    a) Estabilidad de paginación por cursor ante inserción concurrente intermedia.
    b) Recuperación doblemente idempotente y ciclo completo migrate -> rollback -> migrate
       sin pérdida de registros ni duplicación.
    """
    # Parte A: Paginación estable ante inserción concurrente intermedia
    col_pag = db_conn["test_m12_concurrent_col"]
    setup_indexes(db_conn, "test_m12_concurrent_col")

    id_base = int(ObjectId().binary.hex(), 16)
    base_ids = [ObjectId(f"{id_base + step:024x}") for step in range(10, 70, 10)]
    col_pag.insert_many([
        {"_id": base_ids[idx], "eventId": f"test_m12_pag_{idx}", "label": f"D{idx}"}
        for idx in range(6)
    ])

    page_1 = paginate_by_cursor(collection=col_pag, limit=3, sort_direction=ASCENDING)
    assert [d["label"] for d in page_1["items"]] == ["D0", "D1", "D2"]

    # Inserción concurrente previa al cursor de página 1
    col_pag.insert_one({
        "_id": ObjectId(f"{id_base + 15:024x}"),
        "eventId": "test_m12_pag_phantom",
        "label": "D_PHANTOM",
    })

    page_2 = paginate_by_cursor(
        collection=col_pag,
        last_id=page_1["next_cursor"],
        limit=3,
        sort_direction=ASCENDING,
    )
    assert [d["label"] for d in page_2["items"]] == ["D3", "D4", "D5"]

    # Parte B: Recuperación doblemente idempotente + rollback v2 -> v1 -> v2
    fixture = load_drill_fixture()
    assert len(fixture["baseline_events"]) >= 2

    recuperar_desde_fixture(db_conn, "fixtures/telemetry_backup.json")
    count_after_restore_1 = db_conn["eventos_operativos"].count_documents({})
    recuperar_desde_fixture(db_conn, "fixtures/telemetry_backup.json")
    count_after_restore_2 = db_conn["eventos_operativos"].count_documents({})
    assert count_after_restore_1 == count_after_restore_2

    db_conn["eventos_operativos"].insert_one({
        "eventId": "test_m12_rollback_probe",
        "type": "temperature_reading",
        "source": "sensor-m12-probe",
        "timestamp": "2026-11-20T09:00:00+00:00",
        "payload": {"temperature": 26.7},
    })

    migrar_documentos_v2(db_conn)
    count_before_rb = db_conn["eventos_operativos"].count_documents({})

    revertir_migracion_v1(db_conn)
    count_during_rb = db_conn["eventos_operativos"].count_documents({})
    assert count_during_rb == count_before_rb

    probe_v1 = db_conn["eventos_operativos"].find_one({"eventId": "test_m12_rollback_probe"})
    assert probe_v1 is not None
    assert "schemaVersion" not in probe_v1
    assert probe_v1["payload"]["temperature"] == 26.7

    migrar_documentos_v2(db_conn)
    second_pass = migrar_documentos_v2(db_conn)
    assert second_pass["matched"] == 0
    assert second_pass["modified"] == 0


def test_caso_limite_2_rafaga_abuso_con_secretos_anidados_y_remediacion(db_conn):
    """
    CASO LÍMITE 2:
    Evalúa la frontera exacta del umbral de abuso (ABUSE_THRESHOLD = 3):
    - Con 2 intentos DENIED no debe disparar bloqueo todavía.
    - Con el 3er intento DENIED debe activar trigger_remediation (`is_blocked=True`,
      alerta `ABUSE_DETECTED`), manteniendo intacto el payload en memoria y sin
      filtrar ningún secreto anidado en `audit_logs`.
    """
    actor = "test_m12_limite_intruder"
    payload_anidado = {
        "eventId": "test_m12_abuse_payload",
        "password": "clave_falsa_m12_supersecreta",
        "nested": {
            "token": "eyJfake_m12_nested_jwt_secret",
            "deep": {
                "api_key": "FAKE-DEEP-M12-KEY-9999",
                "credential": "credencial_falsa_profunda",
            },
            "node": "edge-gateway-01",
        },
    }
    copia_inmutable = copy.deepcopy(payload_anidado)

    # 1. Dos intentos fallidos: justo por debajo del umbral (threshold=3)
    for idx in range(2):
        audit_event(
            db=db_conn,
            actor=actor,
            action="delete",
            resource="eventos_operativos",
            result="DENIED",
            payload=payload_anidado,
        )

    assert payload_anidado == copia_inmutable
    pre_remediation = evaluate_and_remediate_if_needed(
        db=db_conn, actor=actor, window_seconds=60, threshold=3
    )
    assert pre_remediation is None
    assert db_conn["user_profiles"].find_one({"actor": actor}) is None

    # 2. Tercer intento fallido: alcanza el umbral exacto y activa remediación
    audit_event(
        db=db_conn,
        actor=actor,
        action="insert",
        resource="eventos_operativos",
        result="DENIED",
        payload=payload_anidado,
    )
    remediation = evaluate_and_remediate_if_needed(
        db=db_conn, actor=actor, window_seconds=60, threshold=3
    )
    assert remediation is not None
    assert remediation["is_blocked"] is True

    perfil = db_conn["user_profiles"].find_one({"actor": actor})
    assert perfil is not None
    assert perfil["is_blocked"] is True

    alerta = db_conn["audit_logs"].find_one({
        "actor": actor,
        "action": "ABUSE_DETECTED",
        "result": "ALERT",
    })
    assert alerta is not None

    # 3. Verificar cero secretos en texto plano en todos los logs generados para el actor
    logs_actor = list(db_conn["audit_logs"].find({"actor": actor}))
    assert len(logs_actor) >= 4
    serializado = str(logs_actor)
    for secreto in (
        "clave_falsa_m12_supersecreta",
        "eyJfake_m12_nested_jwt_secret",
        "FAKE-DEEP-M12-KEY-9999",
        "credencial_falsa_profunda",
    ):
        assert secreto not in serializado
    assert "edge-gateway-01" in serializado


# ==============================================================================
# 3. FALLO DECLARADO: Violaciones de Contrato, Seguridad y Recuperación
# ==============================================================================

def test_fallo_declarado_violaciones_de_contrato_seguridad_y_recuperacion(db_conn):
    """
    FALLO DECLARADO:
    Verifica que las condiciones de error críticas del sistema integrado fallen de
    manera explícita y determinista con las excepciones declaradas:
    1. RBAC: acceso no autorizado -> `PermissionError`.
    2. Paginación: límite <= 0 u operador prohibido -> `ValueError`.
    3. Contrato documental: documento corrupto sin campos requeridos -> `WriteError`.
    4. Recuperación: fixture inexistente -> `FileNotFoundError` con trazabilidad en auditoría.
    """
    # 1. Violaciones RBAC
    with pytest.raises(PermissionError):
        check_permission(actor_role="cdrl_reader", action="insert", resource="eventos_operativos")

    with pytest.raises(PermissionError):
        check_permission(actor_role="cdrl_writer", action="find", resource="audit_logs")

    # 2. Violaciones de contrato de paginación
    with pytest.raises(ValueError):
        paginate_by_cursor(collection=db_conn["eventos_operativos"], limit=0)

    with pytest.raises(ValueError):
        paginate_by_cursor(collection=db_conn["eventos_operativos"], limit=5, operator="$regex")

    # 3. Violación de esquema $jsonSchema v2 en eventos_operativos
    doc_corrupto = {"eventId": "test_m12_corrupto", "type": "invalid_payload"}
    with pytest.raises(WriteError):
        db_conn["eventos_operativos"].insert_one(doc_corrupto)

    # 4. Archivo de respaldo inexistente en recuperación
    with pytest.raises(FileNotFoundError):
        recuperar_desde_fixture(db_conn, "fixtures/no_existe_m12_drill.json")

    log_fallo = db_conn["audit_logs"].find_one({"action": "RESTORE", "result": "FAILED"})
    assert log_fallo is not None
