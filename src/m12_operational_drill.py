"""
Orquestador del Ensayo Operativo Integral CDRL (Hito M12 - Semana 12)
CDRL - Centralized Data Repository

Integra los subsistemas relacional (PostgreSQL, M01-M03) y documental (MongoDB, M04-M09)
para ejecutar un ensayo operativo reproducible que cubre:
1. Verificación de salud e invariantes (PostgreSQL + MongoDB).
2. Carga sintética determinista y medición de paginación por cursores vs offset (p50 / p95).
3. Inyección de fallo controlado, recuperación idempotente (RTO) y rollback v2 -> v1 -> v2.
4. Controles RBAC, auditoría con enmascaramiento recursivo y remediación ante abuso.
5. Reporte machine-readable en `artifacts/m12_operational_drill.json` con comunicación honesta de límites.
"""

import os
import sys
import json
import copy
import time
import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import psycopg2
from pymongo import ASCENDING, DESCENDING, UpdateOne

from src.m06_recovery import simular_falla_y_recuperar
from src.m07_migration import (
    evolucionar_esquema_v2,
    migrar_documentos_v2,
    revertir_migracion_v1,
)
from src.m08_pagination import setup_indexes, paginate_by_cursor
from src.m08_benchmark import (
    inyectar_carga_sintetica,
    calcular_percentil,
    obtener_info_entorno,
    benchmark_offset_pagination,
)
from src.m09_security import (
    get_db,
    check_permission,
    audit_event,
    evaluate_and_remediate_if_needed,
)


DEFAULT_FIXTURE_PATH = "fixtures/m12_operational_drill.json"
DEFAULT_OUTPUT_PATH = "artifacts/m12_operational_drill.json"


def load_drill_fixture(fixture_path: Optional[str] = None) -> Dict[str, Any]:
    """Carga el fixture sintético del ensayo operativo desde la ruta configurada."""
    ruta = fixture_path or os.getenv("FIXTURE_M12_DRILL_PATH", DEFAULT_FIXTURE_PATH)
    path_obj = Path(ruta)
    if not path_obj.exists():
        raise FileNotFoundError(f"Fixture de ensayo operativo no encontrado: {ruta}")
    return json.loads(path_obj.read_text(encoding="utf-8"))


def check_postgres_health() -> Dict[str, Any]:
    """
    Verifica conectividad, tablas críticas e invariantes básicos en PostgreSQL
    leyendo configuración exclusivamente desde variables de entorno.
    """
    dbname = os.getenv("POSTGRES_DB")
    user = os.getenv("POSTGRES_USER")
    password = os.getenv("POSTGRES_PASSWORD")
    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")

    if not dbname or not user or not password:
        return {
            "status": "UNCONFIGURED",
            "connected": False,
            "error": "Faltan variables de entorno POSTGRES_DB, POSTGRES_USER o POSTGRES_PASSWORD.",
        }

    try:
        conn = psycopg2.connect(
            dbname=dbname,
            user=user,
            password=password,
            host=host,
            port=port,
            connect_timeout=3,
        )
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM telemetry;")
            telemetry_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM devices;")
            devices_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM telemetry_events;")
            events_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM telemetry_operator_view;")
            view_count = int(cur.fetchone()[0])
        conn.close()
        return {
            "status": "OK",
            "connected": True,
            "telemetry_count": telemetry_count,
            "devices_count": devices_count,
            "telemetry_events_count": events_count,
            "operator_view_count": view_count,
        }
    except Exception as exc:
        return {
            "status": "UNAVAILABLE",
            "connected": False,
            "error": str(exc),
        }


def check_system_health(db, collection_name: str = "eventos_operativos") -> Dict[str, Any]:
    """
    Valida conectividad de ambos motores (PostgreSQL y MongoDB), garantiza
    el esquema v2 ($jsonSchema) e índices compuestos en MongoDB y captura metadatos del entorno.
    """
    db.command("ping")
    evolucionar_esquema_v2(db)
    indices = setup_indexes(db, collection_name)
    pg_health = check_postgres_health()
    env_info = obtener_info_entorno(db)

    return {
        "environment": env_info,
        "postgres": pg_health,
        "mongodb": {
            "status": "OK",
            "database": db.name,
            "collection": collection_name,
            "indexes_ensured": indices,
            "total_documents": db[collection_name].count_documents({}),
        },
    }


def _upsert_baseline_events(db, baseline_events: List[Dict[str, Any]], collection_name: str) -> int:
    """Inserta o actualiza de forma idempotente los eventos base del fixture."""
    if not baseline_events:
        return 0
    operaciones = [
        UpdateOne({"eventId": doc["eventId"]}, {"$set": copy.deepcopy(doc)}, upsert=True)
        for doc in baseline_events
    ]
    db[collection_name].bulk_write(operaciones, ordered=False)
    return len(operaciones)


def _summarize_latencies(latencies_ms: List[float]) -> Dict[str, Any]:
    """Calcula estadísticas p50, p95, promedio, mínimo y máximo en milisegundos."""
    if not latencies_ms:
        return {
            "sample_size": 0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "avg_ms": 0.0,
            "min_ms": 0.0,
            "max_ms": 0.0,
        }
    return {
        "sample_size": len(latencies_ms),
        "p50_ms": round(calcular_percentil(latencies_ms, 50), 4),
        "p95_ms": round(calcular_percentil(latencies_ms, 95), 4),
        "avg_ms": round(sum(latencies_ms) / len(latencies_ms), 4),
        "min_ms": round(min(latencies_ms), 4),
        "max_ms": round(max(latencies_ms), 4),
    }


def _measure_cursor_pagination(
    collection,
    filter_query: Dict[str, Any],
    pivot_offset: int,
    page_size: int,
    iterations: int,
) -> List[float]:
    """Mide la latencia de paginate_by_cursor anclada a un cursor profundo real."""
    pivot_docs = list(
        collection.find(filter_query)
        .sort([("_id", DESCENDING)])
        .skip(pivot_offset)
        .limit(1)
    )
    pivot_id = pivot_docs[0]["_id"] if pivot_docs else None

    latencies_ms: List[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        paginate_by_cursor(
            collection=collection,
            filter_query=filter_query,
            last_id=pivot_id,
            limit=page_size,
            sort_direction=DESCENDING,
        )
        t1 = time.perf_counter()
        latencies_ms.append((t1 - t0) * 1000.0)
    return latencies_ms


def _verify_cursor_traversal_integrity(
    collection,
    filter_query: Dict[str, Any],
    page_size: int,
    max_pages: int = 10,
) -> Dict[str, Any]:
    """Recorre páginas consecutivas con cursor verificando ausencia de duplicados."""
    seen_ids = set()
    pages_checked = 0
    cursor_id = None
    duplicate_detected = False

    while pages_checked < max_pages:
        page = paginate_by_cursor(
            collection=collection,
            filter_query=filter_query,
            last_id=cursor_id,
            limit=page_size,
            sort_direction=ASCENDING,
        )
        page_ids = [doc["_id"] for doc in page["items"]]
        if any(doc_id in seen_ids for doc_id in page_ids):
            duplicate_detected = True
        seen_ids.update(page_ids)
        pages_checked += 1
        if not page["has_next"] or not page["next_cursor"]:
            break
        cursor_id = page["next_cursor"]

    return {
        "pages_checked": pages_checked,
        "unique_records_traversed": len(seen_ids),
        "duplicate_detected": duplicate_detected,
    }


def run_load_and_pagination_drill(
    db,
    fixture: Dict[str, Any],
    docs_count: Optional[int] = None,
    iterations: Optional[int] = None,
    page_size: Optional[int] = None,
    collection_name: str = "eventos_operativos",
) -> Dict[str, Any]:
    """
    Inyecta carga sintética reproducible, ejecuta paginación por cursor y offset,
    y reporta percentiles p50/p95 reales junto con verificación de integridad secuencial.
    """
    limits = fixture.get("limits_and_thresholds", {})
    seed = int(fixture.get("_meta", {}).get("seed", 42))
    total_docs = docs_count if docs_count is not None else int(
        os.getenv("DRILL_WORKLOAD_DOCS", str(limits.get("workload_docs_default", 200)))
    )
    total_iters = iterations if iterations is not None else int(
        os.getenv("DRILL_BENCHMARK_ITERATIONS", str(limits.get("benchmark_iterations_default", 50)))
    )
    effective_page_size = page_size if page_size is not None else int(
        os.getenv("DRILL_PAGE_SIZE", str(limits.get("page_size_default", 20)))
    )
    configured_offset = int(limits.get("deep_offset_baseline", 100))

    _upsert_baseline_events(db, fixture.get("baseline_events", []), collection_name)
    inyectar_carga_sintetica(db, collection_name=collection_name, total_docs=total_docs, seed=seed)

    collection = db[collection_name]
    filtro = {"type": "temperature_reading"}
    matching_count = collection.count_documents(filtro)
    effective_offset = max(0, min(configured_offset, max(0, matching_count - effective_page_size)))

    offset_latencies = benchmark_offset_pagination(
        coleccion=collection,
        filtro=filtro,
        offset=effective_offset,
        page_size=effective_page_size,
        iteraciones=total_iters,
    )
    cursor_latencies = _measure_cursor_pagination(
        collection=collection,
        filter_query=filtro,
        pivot_offset=effective_offset,
        page_size=effective_page_size,
        iterations=total_iters,
    )
    traversal = _verify_cursor_traversal_integrity(
        collection=collection,
        filter_query=filtro,
        page_size=effective_page_size,
    )

    offset_stats = _summarize_latencies(offset_latencies)
    cursor_stats = _summarize_latencies(cursor_latencies)
    p95_target_ms = float(limits.get("max_cursor_p95_target_ms", 50.0))

    return {
        "seed": seed,
        "synthetic_docs_injected": total_docs,
        "matching_filtered_docs": matching_count,
        "total_collection_docs": collection.count_documents({}),
        "page_size": effective_page_size,
        "configured_deep_offset": configured_offset,
        "effective_deep_offset": effective_offset,
        "iterations": total_iters,
        "offset_pagination": offset_stats,
        "cursor_pagination": cursor_stats,
        "cursor_p95_within_target": cursor_stats["p95_ms"] <= p95_target_ms,
        "p95_target_ms": p95_target_ms,
        "sequential_traversal": traversal,
    }


def run_fault_and_recovery_drill(
    db,
    fixture: Dict[str, Any],
    collection_name: str = "eventos_operativos",
    run_backup_simulation: bool = True,
) -> Dict[str, Any]:
    """
    Ejecuta dos ensayos de fallo y recuperación:
    1. Pérdida controlada de eventos críticos en MongoDB y restauración idempotente (RTO).
    2. Rollback determinista de esquema v2 -> v1 y re-migración segura a v2 sin pérdida de datos.
    """
    baseline_events = fixture.get("baseline_events", [])
    baseline_ids = [doc["eventId"] for doc in baseline_events]
    target_ids = fixture.get("fault_scenarios", {}).get("document_loss_drill", {}).get("target_event_ids", [])

    _upsert_baseline_events(db, baseline_events, collection_name)
    collection = db[collection_name]

    # --- 1. Inyección de pérdida controlada y restauración idempotente ---
    count_before_loss = collection.count_documents({"eventId": {"$in": baseline_ids}})
    delete_res = collection.delete_many({"eventId": {"$in": target_ids}})
    count_during_loss = collection.count_documents({"eventId": {"$in": baseline_ids}})

    audit_event(
        db=db,
        actor="m12_drill_orchestrator",
        action="CONTROLLED_FAULT_INJECTION",
        resource=collection_name,
        result="SUCCESS",
        payload={"deleted_event_ids": target_ids, "deleted_count": delete_res.deleted_count},
    )

    t0 = time.perf_counter()
    _upsert_baseline_events(db, baseline_events, collection_name)
    t1 = time.perf_counter()
    rto_ms = (t1 - t0) * 1000.0

    count_after_restore_1 = collection.count_documents({"eventId": {"$in": baseline_ids}})
    # Segunda restauración para demostrar idempotencia sin duplicación
    _upsert_baseline_events(db, baseline_events, collection_name)
    count_after_restore_2 = collection.count_documents({"eventId": {"$in": baseline_ids}})

    audit_event(
        db=db,
        actor="m12_drill_orchestrator",
        action="IDEMPOTENT_RECOVERY",
        resource=collection_name,
        result="SUCCESS",
        payload={"restored_count": count_after_restore_1, "rto_ms": round(rto_ms, 4)},
    )

    backup_metrics = None
    if run_backup_simulation and collection_name == "eventos_operativos":
        backup_metrics = simular_falla_y_recuperar(db)

    # --- 2. Rollback de esquema v2 -> v1 y re-migración idempotente ---
    migrar_documentos_v2(db)
    total_before_rollback = collection.count_documents({})
    rollback_res = revertir_migracion_v1(db)
    total_after_rollback = collection.count_documents({})

    sample_v2_id = next(
        (doc["eventId"] for doc in baseline_events if doc.get("schemaVersion") == 2),
        baseline_ids[0] if baseline_ids else None,
    )
    doc_reverted = collection.find_one({"eventId": sample_v2_id}) if sample_v2_id else None
    v2_metadata_removed = bool(
        doc_reverted is not None
        and "schemaVersion" not in doc_reverted
        and "firmwareVersion" not in doc_reverted
    )

    remigrate_res = migrar_documentos_v2(db)
    remigrate_noop = migrar_documentos_v2(db)
    total_after_remigrate = collection.count_documents({})

    rto_target_ms = float(fixture.get("limits_and_thresholds", {}).get("recovery_rto_target_ms", 5000.0))

    return {
        "data_loss_drill": {
            "target_event_ids": target_ids,
            "baseline_count_before": count_before_loss,
            "deleted_count": delete_res.deleted_count,
            "baseline_count_during_fault": count_during_loss,
            "baseline_count_after_restore": count_after_restore_1,
            "baseline_count_after_idempotent_retry": count_after_restore_2,
            "data_loss_remaining": max(0, count_before_loss - count_after_restore_1),
            "rto_ms": round(rto_ms, 4),
            "rto_within_target": rto_ms <= rto_target_ms,
            "rto_target_ms": rto_target_ms,
            "idempotent_recovery_verified": count_before_loss == count_after_restore_1 == count_after_restore_2,
        },
        "backup_fixture_simulation": backup_metrics,
        "schema_rollback_drill": {
            "total_docs_before_rollback": total_before_rollback,
            "docs_reverted_to_v1": rollback_res.get("modified", 0),
            "total_docs_after_rollback": total_after_rollback,
            "zero_data_loss_on_rollback": total_before_rollback == total_after_rollback,
            "v2_metadata_removed_verified": v2_metadata_removed,
            "docs_remigrated_to_v2": remigrate_res.get("modified", 0),
            "remigration_second_pass_matched": remigrate_noop.get("matched", -1),
            "total_docs_after_remigrate": total_after_remigrate,
        },
    }


def _contains_plaintext_secret(serialized_doc: str, secret_values: List[str]) -> bool:
    """Comprueba si algún valor secreto sintético aparece sin enmascarar en texto serializado."""
    return any(val in serialized_doc for val in secret_values)


def run_security_and_abuse_drill(db, fixture: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ejecuta verificación RBAC, enmascaramiento recursivo de secretos en auditoría
    y activación de remediación automática ante ráfaga de intentos denegados.
    """
    sec_cfg = fixture.get("security_drill_scenarios", {})
    authorized_ops = sec_cfg.get("authorized_operations", [])
    mask_payload = copy.deepcopy(sec_cfg.get("secret_masking_payload", {}))
    abuse_cfg = sec_cfg.get("abuse_burst", {})

    # 1. Operaciones autorizadas
    authorized_passed = 0
    for op in authorized_ops:
        if check_permission(actor_role=op["role"], action=op["action"], resource=op["resource"]):
            audit_event(
                db=db,
                actor=op["actor"],
                action=op["action"],
                resource=op["resource"],
                result="SUCCESS",
                payload={"drill": "m12_authorized"},
            )
            authorized_passed += 1

    # 2. Enmascaramiento recursivo sin mutar memoria
    mask_copy = copy.deepcopy(mask_payload)
    secret_literals = [
        str(mask_payload.get("password", "")),
        str(mask_payload.get("token", "")),
        str(mask_payload.get("api_key", "")),
        str(mask_payload.get("auth_config", {}).get("secret", "")),
        str(mask_payload.get("auth_config", {}).get("credential", "")),
    ]
    secret_literals = [s for s in secret_literals if s]

    audit_masked = audit_event(
        db=db,
        actor="drill_masking_verifier",
        action="insert",
        resource="eventos_operativos",
        result="DENIED",
        payload=mask_payload,
    )
    persisted_masked = db["audit_logs"].find_one({"audit_id": audit_masked["audit_id"]})
    memory_unmutated = mask_payload == mask_copy
    plaintext_leaked = _contains_plaintext_secret(str(persisted_masked), secret_literals)

    # 3. Rechazo RBAC declarado y ráfaga de abuso
    intruder_actor = abuse_cfg.get("actor", "actor_ensayo_m12_intruder")
    # Limpiar trazas previas del actor sintético del ensayo para garantizar repetibilidad
    db["audit_logs"].delete_many({"actor": intruder_actor})
    db["audit_log"].delete_many({"actor": intruder_actor})
    db["user_profiles"].delete_many({"actor": intruder_actor})

    denied_count = 0
    for attempt in abuse_cfg.get("attempts", []):
        try:
            check_permission(
                actor_role=attempt["role"],
                action=attempt["action"],
                resource=attempt["resource"],
            )
        except PermissionError:
            denied_count += 1
            audit_event(
                db=db,
                actor=intruder_actor,
                action=attempt["action"],
                resource=attempt["resource"],
                result="DENIED",
                payload=attempt.get("payload", {}),
            )

    limits = fixture.get("limits_and_thresholds", {})
    threshold = int(os.getenv("ABUSE_THRESHOLD", str(limits.get("abuse_threshold", 3))))
    window_seconds = int(os.getenv("ABUSE_WINDOW_SECONDS", str(limits.get("abuse_window_seconds", 60))))

    remediation_result = evaluate_and_remediate_if_needed(
        db=db,
        actor=intruder_actor,
        window_seconds=window_seconds,
        threshold=threshold,
    )
    blocked_profile = db["user_profiles"].find_one({"actor": intruder_actor})
    alert_doc = db["audit_logs"].find_one({
        "actor": intruder_actor,
        "action": "ABUSE_DETECTED",
        "result": "ALERT",
    })

    return {
        "authorized_operations_checked": len(authorized_ops),
        "authorized_operations_passed": authorized_passed,
        "secret_masking": {
            "memory_unmutated": memory_unmutated,
            "plaintext_secrets_leaked": plaintext_leaked,
            "sanitized_marker_present": persisted_masked is not None
            and "***" in str(persisted_masked.get("payload", {}).get("password", "")),
        },
        "abuse_remediation": {
            "actor": intruder_actor,
            "denied_attempts_triggered": denied_count,
            "threshold": threshold,
            "window_seconds": window_seconds,
            "remediation_triggered": remediation_result is not None,
            "actor_blocked_in_db": bool(blocked_profile and blocked_profile.get("is_blocked") is True),
            "alert_logged_in_audit": alert_doc is not None,
        },
    }


def build_known_limits(
    load_metrics: Dict[str, Any],
    recovery_metrics: Dict[str, Any],
    security_metrics: Dict[str, Any],
    health: Dict[str, Any],
) -> List[Dict[str, str]]:
    """
    Documenta los límites técnicos reales y condiciones experimentales del ensayo
    sin extrapolar ni exagerar conclusiones hacia entornos productivos distribuidos.
    """
    pg_status = health.get("postgres", {}).get("status", "UNKNOWN")
    return [
        {
            "area": "Topología y Red",
            "limit": (
                "Las métricas p50/p95 y RTO fueron medidas sobre contenedores Docker Compose locales "
                "(single-node, red loopback sin latencia multi-AZ ni contención de IOPS compartidos). "
                "No representan latencias absolutas de producción en AWS RDS / DocumentDB."
            ),
        },
        {
            "area": "Escala de Carga Sintética",
            "limit": (
                f"El ensayo inyectó {load_metrics.get('synthetic_docs_injected', 0)} documentos sintéticos "
                f"(con {load_metrics.get('matching_filtered_docs', 0)} coincidentes para el filtro de lectura). "
                "La ventaja de paginación por cursor O(1) sobre skip/limit O(N) se observa de forma acotada "
                "al working set en memoria RAM de MongoDB."
            ),
        },
        {
            "area": "Consumo de Memoria en Restauración",
            "limit": (
                "La restauración idempotente carga el archivo JSON del fixture en memoria antes de ejecutar "
                "bulk_write(UpdateOne); backups superiores a la RAM disponible requieren lectura por streaming (chunking)."
            ),
        },
        {
            "area": "Alcance de Enmascaramiento",
            "limit": (
                "sanitize_payload enmascara campos por coincidencia exacta de nombre de llave (AUDIT_MASKED_FIELDS). "
                "No inspecciona patrones regex ni tokens JWT incrustados dentro de cadenas de texto libre en campos no listados."
            ),
        },
        {
            "area": "Estado de Integración Relacional",
            "limit": (
                f"Verificación de salud PostgreSQL reportó estado '{pg_status}' en este nodo; "
                "la revocación de sesiones MongoDB (killAllSessions) requiere privilegios administrativos y "
                "no sustituye políticas de firewall/Security Groups en AWS Academy Learner Lab."
            ),
        },
    ]


def execute_operational_drill(
    output_path: str = DEFAULT_OUTPUT_PATH,
    fixture_path: Optional[str] = None,
    docs_count: Optional[int] = None,
    iterations: Optional[int] = None,
    page_size: Optional[int] = None,
    collection_name: str = "eventos_operativos",
    run_backup_simulation: bool = True,
) -> Dict[str, Any]:
    """Ejecuta el ensayo operativo completo de CDRL y persiste el reporte JSON en artifacts/."""
    fixture = load_drill_fixture(fixture_path)
    db = get_db()

    health = check_system_health(db, collection_name=collection_name)
    load_metrics = run_load_and_pagination_drill(
        db=db,
        fixture=fixture,
        docs_count=docs_count,
        iterations=iterations,
        page_size=page_size,
        collection_name=collection_name,
    )
    recovery_metrics = run_fault_and_recovery_drill(
        db=db,
        fixture=fixture,
        collection_name=collection_name,
        run_backup_simulation=run_backup_simulation,
    )
    security_metrics = run_security_and_abuse_drill(db=db, fixture=fixture)
    known_limits = build_known_limits(load_metrics, recovery_metrics, security_metrics, health)

    all_checks_ok = (
        health["mongodb"]["status"] == "OK"
        and not load_metrics["sequential_traversal"]["duplicate_detected"]
        and recovery_metrics["data_loss_drill"]["data_loss_remaining"] == 0
        and recovery_metrics["data_loss_drill"]["idempotent_recovery_verified"]
        and recovery_metrics["schema_rollback_drill"]["zero_data_loss_on_rollback"]
        and security_metrics["secret_masking"]["memory_unmutated"]
        and not security_metrics["secret_masking"]["plaintext_secrets_leaked"]
        and security_metrics["abuse_remediation"]["actor_blocked_in_db"]
        and security_metrics["abuse_remediation"]["alert_logged_in_audit"]
    )

    report = {
        "milestone": "m12-ensayo-operativo",
        "week": 12,
        "semana": 12,
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "overall_status": "PASSED" if all_checks_ok else "FAILED",
        "health": health,
        "load_metrics": load_metrics,
        "fault_and_recovery": recovery_metrics,
        "security_audit": security_metrics,
        "known_limits": known_limits,
    }

    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _print_summary(report, out_file)
    return report


def _print_summary(report: Dict[str, Any], out_file: Path) -> None:
    """Imprime un resumen legible por consola del ensayo operativo M12 (Semana 12)."""
    load_m = report["load_metrics"]
    rec_m = report["fault_and_recovery"]["data_loss_drill"]
    rb_m = report["fault_and_recovery"]["schema_rollback_drill"]
    sec_m = report["security_audit"]

    print("\n" + "=" * 72)
    print("   CDRL — ENSAYO OPERATIVO INTEGRAL (M12 - SEMANA 12)")
    print("=" * 72)
    print(f" Estado general        : {report['overall_status']}")
    print(f" PostgreSQL            : {report['health']['postgres']['status']}")
    print(f" MongoDB               : {report['health']['mongodb']['status']}")
    print(
        f" Paginación Cursor     : p50={load_m['cursor_pagination']['p50_ms']:.4f} ms | "
        f"p95={load_m['cursor_pagination']['p95_ms']:.4f} ms (N={load_m['iterations']})"
    )
    print(
        f" Paginación Offset     : p50={load_m['offset_pagination']['p50_ms']:.4f} ms | "
        f"p95={load_m['offset_pagination']['p95_ms']:.4f} ms (offset={load_m['effective_deep_offset']})"
    )
    print(
        f" Recuperación Fallo    : RTO={rec_m['rto_ms']:.4f} ms | "
        f"pérdida_residual={rec_m['data_loss_remaining']} | idempotente={rec_m['idempotent_recovery_verified']}"
    )
    print(
        f" Rollback v2->v1->v2   : cero_perdida={rb_m['zero_data_loss_on_rollback']} | "
        f"segunda_pasada_noop={rb_m['remigration_second_pass_matched'] == 0}"
    )
    print(
        f" Seguridad & Abuso     : secretos_filtrados={sec_m['secret_masking']['plaintext_secrets_leaked']} | "
        f"actor_bloqueado={sec_m['abuse_remediation']['actor_blocked_in_db']}"
    )
    print(f" Reporte JSON          : {out_file}")
    print("=" * 72 + "\n")


def main():
    parser = argparse.ArgumentParser(description="CDRL M12 (Semana 12) - Orquestador de Ensayo Operativo Integral")
    parser.add_argument("--fixture", type=str, default=None, help="Ruta al fixture sintético JSON")
    parser.add_argument("--output", type=str, default=DEFAULT_OUTPUT_PATH, help="Ruta del reporte machine-readable")
    parser.add_argument("--docs", type=int, default=None, help="Cantidad de documentos sintéticos a inyectar")
    parser.add_argument("--iterations", type=int, default=None, help="Iteraciones del benchmark de lectura")
    parser.add_argument("--page-size", type=int, default=None, help="Tamaño de página para paginación")
    args = parser.parse_args()

    report = execute_operational_drill(
        output_path=args.output,
        fixture_path=args.fixture,
        docs_count=args.docs,
        iterations=args.iterations,
        page_size=args.page_size,
    )
    if report["overall_status"] != "PASSED":
        sys.exit(1)


if __name__ == "__main__":
    main()
