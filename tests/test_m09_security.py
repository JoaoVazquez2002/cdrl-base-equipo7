"""
Pruebas Automatizadas de Seguridad, Control de Acceso (RBAC), Auditoría y Remediación (M09)
CDRL - Centralized Data Repository

Cubre los criterios de evaluación exigidos para el Hito M09:
1. Caso Normal: Operación autorizada exitosa según el rol y colección (RBAC) sin levantar excepciones.
2. Casos Límite (2):
   - Caso Límite 1: Enmascaramiento de secretos (contraseñas, tokens, api_keys, incluyendo anidados)
     al auditar un payload en la base de datos, reemplazando el valor con '*** [SANITIZED] ***'
     sin mutar el diccionario original en memoria.
   - Caso Límite 2: Ejecución de la función de remediación (`trigger_remediation` y
     `evaluate_and_remediate_if_needed`) ante abuso, verificando el bloqueo (`is_blocked=True`)
     en `user_profiles` y el registro de alerta `ABUSE_DETECTED` en `audit_logs`.
3. Fallo Declarado: Intentos de lectura/escritura no autorizados por rol o colección
   levantan explícitamente `PermissionError`.
"""

import copy
import pytest

from src.m09_security import (
    get_db,
    check_permission,
    sanitize_payload,
    audit_event,
    trigger_remediation,
    evaluate_and_remediate_if_needed,
)


@pytest.fixture(scope="module")
def db_conn():
    """
    Fixture de módulo que provee la conexión a la base de datos MongoDB.
    """
    db = get_db()
    yield db


@pytest.fixture(autouse=True)
def clean_security_collections(db_conn):
    """
    Limpia los registros sintéticos de prueba en `audit_logs`, `audit_log` y `user_profiles`
    antes y después de cada test para garantizar aislamiento e idempotencia.
    """
    prefijo_actores = {"$regex": "^test_m09_"}
    db_conn["audit_logs"].delete_many({"actor": prefijo_actores})
    db_conn["audit_log"].delete_many({"actor": prefijo_actores})
    db_conn["user_profiles"].delete_many({"actor": prefijo_actores})

    yield

    db_conn["audit_logs"].delete_many({"actor": prefijo_actores})
    db_conn["audit_log"].delete_many({"actor": prefijo_actores})
    db_conn["user_profiles"].delete_many({"actor": prefijo_actores})


# ==============================================================================
# 1. CASO NORMAL: Operación Autorizada Exitosa
# ==============================================================================

def test_caso_normal_operacion_autorizada_exitosa(db_conn):
    """
    CASO NORMAL:
    Verifica que usuarios con los roles adecuados puedan ejecutar las acciones
    permitidas sobre sus respectivas colecciones sin levantar excepciones,
    y que la operación quede registrada en el log de auditoría con resultado 'SUCCESS'.
    """
    # 1. Rol de lectura consultando 'eventos_operativos'
    assert check_permission(actor_role="cdrl_reader", action="find", resource="eventos_operativos") is True
    assert check_permission(actor_role="reader", action="read", resource="eventos_operativos") is True

    # 2. Rol de escritura leyendo e insertando en 'eventos_operativos'
    assert check_permission(actor_role="cdrl_writer", action="find", resource="eventos_operativos") is True
    assert check_permission(actor_role="cdrl_writer", action="insert", resource="eventos_operativos") is True

    # 3. Rol auditor consultando 'audit_logs'
    assert check_permission(actor_role="cdrl_auditor", action="find", resource="audit_logs") is True

    # 4. Registrar evento de auditoría de una operación normal autorizada
    actor_normal = "test_m09_usuario_escritura"
    payload_operativo = {
        "eventId": "evt-sintetico-m09-001",
        "type": "temperature_reading",
        "metrics": {"temperature": 21.5, "humidity": 60},
    }

    doc_auditoria = audit_event(
        db=db_conn,
        actor=actor_normal,
        action="insert",
        resource="eventos_operativos",
        result="SUCCESS",
        payload=payload_operativo,
    )

    assert doc_auditoria is not None
    assert doc_auditoria["result"] == "SUCCESS"

    # Comprobar persistencia en MongoDB
    registro_bd = db_conn["audit_logs"].find_one({"audit_id": doc_auditoria["audit_id"]})
    assert registro_bd is not None
    assert registro_bd["actor"] == actor_normal
    assert registro_bd["action"] == "insert"
    assert registro_bd["resource"] == "eventos_operativos"
    assert registro_bd["result"] == "SUCCESS"
    assert registro_bd["payload"]["metrics"]["temperature"] == 21.5


# ==============================================================================
# 2. CASOS LÍMITE (2 Casos Exigidos)
# ==============================================================================

def test_caso_limite_1_enmascaramiento_de_secretos_en_auditoria(db_conn):
    """
    CASO LÍMITE 1:
    Verifica que al auditar un payload que contiene contraseñas, tokens y claves
    (tanto en el nivel raíz como anidados), el documento guardado en la base de datos
    reemplace los valores sensibles con '*** [SANITIZED] ***' (conteniendo '***'),
    conservando intactos los campos operativos y sin mutar el diccionario original en memoria.
    """
    actor_test = "test_m09_actor_mascara"
    payload_con_secretos = {
        "eventId": "evt-mask-test-001",
        "password": "clave_falsa_super_secreta_123",
        "token": "eyJfake_jwt_token_sintetico_999",
        "api_key": "FAKE-API-KEY-0000-1111",
        "auth_config": {
            "secret": "secreto_anidado_falso",
            "credential": "credencial_anidada_falsa",
            "region": "us-east-test",
        },
        "datos_normales": {
            "temperatura": 23.4,
            "sensor": "sensor-m09",
        },
    }
    copia_inmutable = copy.deepcopy(payload_con_secretos)

    # Auditar el evento con secretos
    doc_creado = audit_event(
        db=db_conn,
        actor=actor_test,
        action="insert",
        resource="eventos_operativos",
        result="DENIED",
        payload=payload_con_secretos,
    )

    # 1. Garantizar que el diccionario original en memoria NO fue mutado
    assert payload_con_secretos == copia_inmutable
    assert payload_con_secretos["password"] == "clave_falsa_super_secreta_123"

    # 2. Recuperar el log directamente desde la base de datos MongoDB
    log_en_bd = db_conn["audit_logs"].find_one({"audit_id": doc_creado["audit_id"]})
    assert log_en_bd is not None

    payload_guardado = log_en_bd["payload"]

    # 3. Verificar que los campos sensibles fueron reemplazados con '***' ('*** [SANITIZED] ***')
    assert "***" in payload_guardado["password"]
    assert payload_guardado["password"] == "*** [SANITIZED] ***"
    assert "***" in payload_guardado["token"]
    assert "***" in payload_guardado["api_key"]
    assert "***" in payload_guardado["auth_config"]["secret"]
    assert "***" in payload_guardado["auth_config"]["credential"]

    # 4. Asegurar que ningún valor secreto en texto plano exista en el documento persistido
    log_serializado = str(log_en_bd)
    assert "clave_falsa_super_secreta_123" not in log_serializado
    assert "eyJfake_jwt_token_sintetico_999" not in log_serializado
    assert "FAKE-API-KEY-0000-1111" not in log_serializado
    assert "secreto_anidado_falso" not in log_serializado
    assert "credencial_anidada_falsa" not in log_serializado

    # 5. Verificar que los campos no sensibles se conservaron intactos
    assert payload_guardado["eventId"] == "evt-mask-test-001"
    assert payload_guardado["auth_config"]["region"] == "us-east-test"
    assert payload_guardado["datos_normales"]["temperatura"] == 23.4


def test_caso_limite_2_remediacion_ante_abuso_en_bd(db_conn):
    """
    CASO LÍMITE 2:
    Verifica que la función de remediación (`trigger_remediation` y
    `evaluate_and_remediate_if_needed`) actúe correctamente en la base de datos:
    - Marca al actor infractor con `is_blocked = True` e incrementa `remediation_count`
      en la colección `user_profiles`.
    - Inserta una alerta inmutable con `action = 'ABUSE_DETECTED'` y `result = 'ALERT'`
      en la colección `audit_logs`.
    """
    actor_abusivo = "test_m09_actor_abusivo"

    # Simular 3 intentos fallidos ('DENIED') para alcanzar el umbral de abuso (threshold=3)
    for idx in range(3):
        audit_event(
            db=db_conn,
            actor=actor_abusivo,
            action="delete",
            resource="eventos_operativos",
            result="DENIED",
            payload={"attempt": idx + 1, "password": f"intento_secreto_{idx}"},
        )

    # Ejecutar evaluación y remediación automática
    resultado_remediacion = evaluate_and_remediate_if_needed(
        db=db_conn,
        actor=actor_abusivo,
        window_seconds=60,
        threshold=3,
    )

    assert resultado_remediacion is not None
    assert resultado_remediacion["actor"] == actor_abusivo
    assert resultado_remediacion["is_blocked"] is True

    # 1. Verificar en la BD que el perfil del usuario quedó bloqueado en `user_profiles`
    perfil_bd = db_conn["user_profiles"].find_one({"actor": actor_abusivo})
    assert perfil_bd is not None
    assert perfil_bd["is_blocked"] is True
    assert perfil_bd["remediation_count"] >= 1
    assert "Umbral de abuso superado" in perfil_bd["reason"]

    # 2. Verificar en la BD que se generó el evento de auditoría de alerta (`ABUSE_DETECTED`)
    alerta_bd = db_conn["audit_logs"].find_one({
        "actor": actor_abusivo,
        "action": "ABUSE_DETECTED",
        "result": "ALERT",
    })
    assert alerta_bd is not None
    assert alerta_bd["payload"]["is_blocked"] is True


# ==============================================================================
# 3. FALLO DECLARADO: Lecturas y Escrituras No Autorizadas (RBAC)
# ==============================================================================

def test_fallo_declarado_operaciones_no_autorizadas_levantan_permission_error():
    """
    FALLO DECLARADO:
    Verifica que cualquier intento de lectura o escritura no autorizada según la matriz RBAC
    levante explícitamente la excepción `PermissionError`:
    1. Rol de solo lectura (`cdrl_reader`) intentando escribir (`insert`) o eliminar (`delete`)
       en `eventos_operativos`.
    2. Rol de escritura (`cdrl_writer`) intentando leer (`find`) o alterar (`delete`)
       la colección protegida `audit_logs` / `audit_log`.
    3. Rol inexistente o parámetros vacíos.
    """
    # 1. Escritura y borrado no autorizados con rol de solo lectura
    with pytest.raises(PermissionError) as exc_insert:
        check_permission(actor_role="cdrl_reader", action="insert", resource="eventos_operativos")
    assert "Acceso denegado (RBAC)" in str(exc_insert.value)

    with pytest.raises(PermissionError) as exc_delete:
        check_permission(actor_role="cdrl_reader", action="delete", resource="eventos_operativos")
    assert "Acceso denegado (RBAC)" in str(exc_delete.value)

    # 2. Lectura no autorizada sobre el log de auditoría por parte de `cdrl_writer`
    with pytest.raises(PermissionError) as exc_audit_read:
        check_permission(actor_role="cdrl_writer", action="find", resource="audit_logs")
    assert "Acceso denegado (RBAC)" in str(exc_audit_read.value)

    # 3. Rol desconocido fuera de la política de seguridad
    with pytest.raises(PermissionError) as exc_unknown_role:
        check_permission(actor_role="rol_pirata_inexistente", action="find", resource="eventos_operativos")
    assert "no está reconocido" in str(exc_unknown_role.value)

    # 4. Parámetros vacíos o incompletos
    with pytest.raises(PermissionError):
        check_permission(actor_role="", action="find", resource="eventos_operativos")
