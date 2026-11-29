# ADR-012: Integración Operativa CDRL, Ensayo de Carga/Fallo/Seguridad, Runbook y Release (Semana 12 — M12)

## Estado
Aceptado

## Contexto
Entre los hitos anteriores, el equipo desarrolló de forma incremental los componentes del proyecto **Cloud Data Reliability Lab (CDRL)**:
- **Capa Relacional (PostgreSQL, M01–M03):** Contrato de datos, modelo normalizado con llaves foráneas e invariantes `CHECK`/`NOT NULL`, consultas parametrizadas y control de acceso por roles de menor privilegio (`migration_role`, `write_role`, `read_role`, `operation_role` y vista `telemetry_operator_view`).
- **Capa Documental NoSQL (MongoDB, M04–M09):** Colección `eventos_operativos` con validador `$jsonSchema`, índices de idempotencia y consulta, recuperación idempotente tras pérdida controlada (`UpdateOne(..., upsert=True)`), migración compatible *Expand & Contract* (`v1 -> v2`) con rollback, paginación estable por cursores (*Keyset Pagination*) evaluada con percentiles `p50`/`p95`, control RBAC por colección/operación, auditoría con enmascaramiento recursivo y remediación automática ante ráfagas de abuso.

El hito **M12 (Semana 12 — Ensayo Operativo, Runbook y Release)** integra todos estos subsistemas en una única ruta verificable para demostrar que **un tercero puede levantar, verificar y operar el sistema de extremo a extremo**, con trazabilidad explícita entre requisitos y pruebas, un runbook accionable (diagnóstico, recuperación y rollback) y un reporte empírico honesto de `p95`, fallos y límites conocidos.

---

## Decisiones de Arquitectura

### 1. Orquestador Único de Ensayo Operativo (`src/m12_operational_drill.py`)
Se implementa el módulo `src/m12_operational_drill.py` para ejecutar de forma reproducible cinco fases encadenadas usando únicamente configuración por variables de entorno (`.env` / `.env.example`) y fixtures 100 % sintéticos (`fixtures/m12_operational_drill.json`):
1. **Salud e Integridad (`check_system_health`):** Verifica conectividad de PostgreSQL y MongoDB, actualiza el validador `$jsonSchema` v2 (`evolucionar_esquema_v2`) y asegura los índices de paginación (`setup_indexes`).
2. **Carga y Paginación (`run_load_and_pagination_drill`):** Inyecta carga determinista (`seed=42`) con `inyectar_carga_sintetica`, compara latencias reales de paginación por offset (`skip/limit`) frente a paginación por cursor (`paginate_by_cursor`) reportando `p50_ms` y `p95_ms`, y recorre páginas secuenciales verificando cero duplicados.
3. **Fallo, Recuperación y Rollback (`run_fault_and_recovery_drill`):**
   - Elimina de forma controlada eventos base en `eventos_operativos`, registra el incidente en `audit_logs`, ejecuta restauración idempotente midiendo el **RTO (Recovery Time Objective)** y comprueba en una segunda pasada que no hay duplicación.
   - Ejecuta la simulación complementaria de `m06_recovery.simular_falla_y_recuperar` dejando trazabilidad en `artifacts/recovery_metrics.txt`.
   - Ejecuta un ciclo completo de rollback de esquema (`v2 -> v1 -> v2`) con `revertir_migracion_v1` y `migrar_documentos_v2`, comprobando cero pérdida de registros e idempotencia (`matched == 0` en segunda pasada).
4. **Seguridad, Enmascaramiento y Remediación (`run_security_and_abuse_drill`):** Valida permisos RBAC permitidos y denegados, comprueba que `audit_event` enmascare secretos anidados (`"*** [SANITIZED] ***"`) sin mutar memoria, e inyecta una ráfaga de intentos `DENIED` hasta alcanzar `ABUSE_THRESHOLD` para verificar el bloqueo automático (`is_blocked: True` en `user_profiles` y alerta `ABUSE_DETECTED` en `audit_logs`).
5. **Salida Machine-Readable (`artifacts/m12_operational_drill.json`):** Consolida métricas medidas, entorno de ejecución y límites conocidos en formato JSON estructurado, integrado tanto en `make verify` como en `make run` (`src/main.py`).

### 2. Interfaz Única para Terceros (`make setup && make verify && make run`)
Se mantiene sin cambios destructivos el contrato estándar del repositorio:
- `make setup`: Prepara `.env`, levanta Docker Compose (PostgreSQL + MongoDB), aprovisiona roles/esquemas SQL, crea el entorno virtual Python e inicializa las colecciones e índices NoSQL de forma idempotente.
- `make verify`: Ejecuta las suites aisladas (`m07`, `m09`, `m12`), la suite completa (`tests/`) generando JUnit XML en `artifacts/`, y genera `artifacts/m12_operational_drill.json`.
- `make run`: Ejecuta `src/main.py` (verificación integrada + ensayo M06/M07/M12) y comprueba el ciclo seguro `rollback -> migrate`.

### 3. Gobernanza de Secretos y Compatibilidad Cloud / Local
- **Cero secretos en Git:** Toda configuración de base de datos, umbrales de abuso (`ABUSE_THRESHOLD`, `ABUSE_WINDOW_SECONDS`), campos enmascarados (`AUDIT_MASKED_FIELDS`) y parámetros de ensayo (`DRILL_WORKLOAD_DOCS`, `DRILL_BENCHMARK_ITERATIONS`, `DRILL_PAGE_SIZE`) se inyecta mediante `.env` o variables de entorno del sistema.
- **AWS Academy Learner Lab vs. Docker Compose:** Cuando el entorno AWS Academy Learner Lab está habilitado, las mismas variables (`POSTGRES_HOST`, `POSTGRES_PORT`, `MONGO_URI`, etc.) apuntan a las instancias administradas (ej. RDS PostgreSQL) sin modificar código fuente; en ausencia de entorno cloud, Docker Compose provee respaldo reproducible equivalente en funcionalidad lógica.

---

## Matriz de Trazabilidad: Requisitos ↔ Código ↔ Pruebas ↔ Artefactos

| Hito / Requisito | Módulo / Implementación | Pruebas Automatizadas Verificadas | Evidencia / Artefacto |
| :--- | :--- | :--- | :--- |
| **M01 — Contrato de datos relacional e idempotencia** | `db/migrations/01-init.sql`, `db/seed/02-seed.sql`, `Makefile` | `tests/test_db.py::test_caso_normal_lectura_seed`, `test_idempotencia_carga_seed`, `test_caso_limite_1_temperatura_maxima`, `test_caso_limite_2_temperatura_minima`, `test_fallo_declarado_valor_nulo` | `evidence/m01-data-contract.json`, `artifacts/test_results.xml` |
| **M02 — Modelo relacional normalizado, FKs y consultas parametrizadas** | `db/migrations/02-relational-model.sql`, `src/queries/queries.py` | `tests/test_db.py::test_caso_normal_con_fixture`, `test_caso_limite_valor_maximo`, `test_fallo_declarado_invariante`; `tests/test_queries.py` (5 tests) | `evidence/m02-relational-model.json`, `docs/ADR-002-relational-model.md` |
| **M03 — RBAC PostgreSQL, menor privilegio y vista segura** | `db/migrations/00-roles.sh`, `db/migrations/01-init.sql` (`telemetry_operator_view`) | `tests/test_seguridad.py` (6 tests: lectura/escritura/operación + denegación DDL/DELETE/tabla directa) | `evidence/m03-pruebas-seguridad.json`, `docs/ADR-003-roles-privilegios.md` |
| **M04 — Selección NoSQL Document Store y autenticación** | `docker-compose.yml` (`mongodb`), `docs/ADR-004-decision-nosql.md` | `tests/test_nosql.py` (4 tests: inserción, esquema dinámico, búsqueda vacía, fallo de credenciales) | `evidence/m04-nosql-decision.json`, `docs/ADR-004-decision-nosql.md` |
| **M05 — Validación `$jsonSchema` e índice único de idempotencia** | `src/init_mongo.py` | `tests/test_m05_eventos.py` (4 tests: inserción válida, duplicado `DuplicateKeyError`, ausencia, rechazo `WriteError`) | `evidence/m05-document-store.json`, `docs/ADR-005-validacion-indices.md` |
| **M06 — Pérdida controlada, restauración idempotente y auditoría sanitizada** | `src/m06_recovery.py`, `fixtures/telemetry_backup.json` | `tests/test_m06_recovery.py` (6 tests: coexistencia v1/v2, sanitización plana/anidada, idempotencia, archivo ausente, simulación con métricas) | `evidence/m06-nosql-recovery.json`, `artifacts/recovery_metrics.txt` |
| **M07 — Evolución compatible Expand & Contract (Dual-Read) y rollback** | `src/m07_migration.py`, `src/m07_evolucion.py`, `fixtures/telemetry_evolution.json` | `tests/test_m07_evolucion.py` (4 tests: migración v1->v2, idempotencia no-op, rollback sin pérdida, rechazo esquema inválido) | `evidence/m07-evolucion.json`, `artifacts/m07_tests.xml` |
| **M08 — Paginación estable por cursores (sin `.skip()`) y benchmark `p50`/`p95`** | `src/m08_pagination.py`, `src/m08_benchmark.py` | `tests/test_m08_pagination.py` (5 tests: paginación secuencial, colección vacía, estabilidad ante inserción intermedia, cursor malformado, parámetros inválidos) | `evidence/m08-performance.json`, `docs/ADR-008-rendimiento.md` |
| **M09 — RBAC NoSQL por colección, enmascaramiento de auditoría y remediación** | `src/m09_security.py`, `fixtures/m09_audit_payloads.json` | `tests/test_m09_security.py` (4 tests: operación autorizada, enmascaramiento recursivo, remediación y alerta `ABUSE_DETECTED`, fallo `PermissionError`) | `evidence/m09-seguridad.json`, `artifacts/m09_tests.xml` |
| **M12 (Semana 12) — Integración CDRL, ensayo operativo (carga, fallo, seguridad, límites)** | `src/m12_operational_drill.py`, `src/main.py`, `fixtures/m12_operational_drill.json` | `tests/test_m12_operational_drill.py` (4 tests: caso normal integrado, 2 casos límite de concurrencia/rollback y umbral de abuso, fallo declarado multi-capa) | `evidence/m12-ensayo-operativo.json`, `artifacts/m12_operational_drill.json`, `artifacts/m12_tests.xml` |

---

## Runbook Operativo (Guía para Terceros, Diagnóstico, Recuperación y Rollback)

### 1. Levantamiento y Verificación desde Cero (Terceros)
Requisitos previos: Docker / Docker Compose (o variables de entorno apuntando a AWS Academy Learner Lab), Python 3.10+, `make`.

```bash
# 1. Clonar el repositorio e ingresar al directorio
git clone https://github.com/JoaoVazquez2002/cdrl-base-equipo7.git
cd cdrl-base-equipo7

# 2. (Opcional en AWS Learner Lab) Editar .env con endpoints del entorno cloud;
#    en entorno local make setup copia .env.example a .env automáticamente.
make setup

# 3. Ejecutar la batería completa de verificación (50 pruebas) y generar reportes
make verify

# 4. Ejecutar el flujo operativo de extremo a extremo (ruta crítica + rollback check)
make run
```

> **Nota para entornos AWS Academy Learner Lab:** Si PostgreSQL se ejecuta en RDS, exporta `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER` y `POSTGRES_PASSWORD` (y opcionalmente `MONGO_URI`) antes de ejecutar `make verify` / `make run`, sin commitear el archivo `.env`.

### 2. Procedimiento de Diagnóstico

Cuando se detecte degradación, error de conexión o rechazo de operaciones:

1. **Verificar estado de contenedores y puertos (respaldo Docker Compose):**
   ```bash
   docker compose ps
   ```
   Confirmar que `postgres` figure como `healthy` en el puerto `${POSTGRES_PORT:-5432}` y `mongodb` esté arriba en `${MONGO_PORT:-27017}`.

2. **Ejecutar chequeo rápido de salud integrada y generar diagnóstico:**
   ```bash
   PYTHONPATH=. ./venv/bin/python -c "from src.m12_operational_drill import check_system_health; from src.m09_security import get_db; import json; print(json.dumps(check_system_health(get_db()), indent=2, default=str))"
   ```

3. **Inspeccionar trazas de seguridad, eventos denegados y actores bloqueados en MongoDB:**
   ```bash
   PYTHONPATH=. ./venv/bin/python -c "from src.m09_security import get_db; db=get_db(); print('Bloqueados:', list(db['user_profiles'].find({'is_blocked': True}, {'_id':0}))); print('Alertas:', list(db['audit_logs'].find({'result': 'ALERT'}, {'_id':0})))"
   ```

4. **Revisar resultados de pruebas y métricas más recientes:**
   - Pruebas generales: `artifacts/test_results.xml`
   - Ensayo operativo M12 (Semana 12): `artifacts/m12_operational_drill.json`
   - Métricas de recuperación: `artifacts/recovery_metrics.txt`

### 3. Procedimiento de Recuperación ante Fallo o Pérdida de Datos

Si se detecta pérdida parcial o corrupción lógica de eventos en `eventos_operativos`:

1. **Confirmar la anomalía en auditoría y conteo actual:**
   Revisar `db['eventos_operativos'].count_documents({})` y los últimos registros de `audit_logs`.
2. **Ejecutar restauración idempotente desde el backup sintético:**
   ```bash
   PYTHONPATH=. ./venv/bin/python src/m06_recovery.py setup
   ```
   O bien correr la verificación con simulación de recuperación y métricas:
   ```bash
   PYTHONPATH=. ./venv/bin/python src/m06_recovery.py demo
   ```
   Este flujo usa `UpdateOne({"eventId": ...}, {"$set": doc}, upsert=True)`, por lo que **no duplica** documentos existentes y restaura los faltantes.
3. **Verificar consistencia posterior:**
   Confirmar que `artifacts/recovery_metrics.txt` indique `Consistencia de datos: OK / CONSISTENTE` y volver a correr `make verify`.

### 4. Procedimiento de Rollback

#### A. Rollback de Esquema Documental (`v2 -> v1`)
Si un consumidor legacy falla tras una migración a `v2` o se requiere revertir metadatos de versión:
1. **Ejecutar rollback determinista (sin eliminar registros ni métricas troncales):**
   ```bash
   PYTHONPATH=. ./venv/bin/python src/m07_migration.py rollback
   ```
2. **Validar compatibilidad e integridad:**
   ```bash
   PYTHONPATH=. ./venv/bin/pytest tests/test_m07_evolucion.py -v
   ```
3. **Re-aplicar migración cuando el incidente esté resuelto:**
   ```bash
   PYTHONPATH=. ./venv/bin/python src/m07_migration.py migrate
   ```

#### B. Contención y Rollback ante Incidente de Seguridad / Abuso
1. Si un actor dispara alertas `ABUSE_DETECTED`, verificar su bloqueo en `user_profiles` (`is_blocked: True`).
2. Para desbloquear un actor legítimo tras investigar falsos positivos o rotar sus credenciales:
   - Actualizar las credenciales en `.env` (o Secrets Manager / variables de entorno).
   - Para PostgreSQL, re-aplicar roles idempotentes con `docker compose exec -T postgres bash /docker-entrypoint-initdb.d/00-roles.sh`.
   - Limpiar el estado de bloqueo solo tras verificación del incidente.

---

## Reporte Empírico (`p50`, `p95`, Fallos) y Comunicación de Límites

### 1. Resultados Observados en el Ensayo M12 — Semana 12 (`artifacts/m12_operational_drill.json`)
Ejecución verificada sobre Ubuntu/WSL2 (Linux `6.6.87.2-microsoft-standard-WSL2`, Python `3.14.4`, PyMongo `4.6.2`, MongoDB `8.3.11`, PostgreSQL `16-alpine`):

| Dimensión Medida | Métrica / Resultado Real Observado | Observación Técnica Honesta |
| :--- | :--- | :--- |
| **Suite Automatizada (`make verify`)** | **50/50 tests PASSED** (en 14.85 s); M12: **4/4 PASSED** (en 5.04 s) | Incluye caso normal, 2 casos límite y fallo declarado multi-capa. |
| **Carga y Paginación por Cursor (`paginate_by_cursor`)** | `p50 = 1.2471 ms` \| `p95 = 2.1507 ms` \| `avg = 1.3221 ms` (`N=50`, `page_size=20`) | 0 duplicados en recorrido secuencial de 56 documentos filtrados (`temperature_reading`). |
| **Carga y Paginación por Offset (`skip/limit`)** | `p50 = 1.1301 ms` \| `p95 = 2.2112 ms` \| `avg = 1.1827 ms` (`offset=36`, `N=50`) | Con 210 docs totales (56 coincidentes), la diferencia frente a cursor es sub-milisegundo en local (~0.06 ms en `p95`). |
| **Fallo 1: Pérdida Controlada y Recuperación** | Eliminados: `2` eventos base (`4 -> 2 -> 4`); **RTO = `1.1719 ms`**; pérdida residual: `0` | Segunda restauración confirmó `0` duplicados (`idempotent_recovery_verified: true`). |
| **Simulación Backup Fixture (`m06_recovery`)** | `210 -> 210` docs (tras eliminación controlada); **Tiempo = `16.654 ms`** | Registrado automáticamente en `artifacts/recovery_metrics.txt`. |
| **Fallo 2: Rollback de Esquema (`v2 -> v1 -> v2`)** | Revertidos: `210/210`; re-migrados: `210/210`; segunda pasada: `0` modificados | Cero pérdida de registros durante la degradación temporal a `v1`. |
| **Seguridad, Auditoría y Remediación** | `3/3` ops autorizadas; `0` secretos en texto plano en `audit_logs`; actor bloqueado al intento `3` | Alerta `ABUSE_DETECTED` persistida en `audit_logs` e `is_blocked=True` en `user_profiles`. |

### 2. Comunicación Explícita de Límites (Sin Exagerar Conclusiones)
Para evitar afirmaciones infundadas sobre rendimiento o resiliencia en producción, se declaran los siguientes límites técnicos observados:

1. **Efecto de Escala en `p95` (Working Set Local):** En el ensayo con 200 documentos sintéticos (`effective_deep_offset=36`, 56 documentos coincidentes), todo el conjunto cabe íntegramente en la caché WiredTiger en RAM, por lo que las latencias `p95` de `skip(36)` (`2.2112 ms`) y de cursor (`2.1507 ms`) se mantienen prácticamente equivalentes dentro del ruido de loopback. La ventaja asintótica $O(1)$ vs $O(N)$ de la paginación por cursores solo se vuelve crítica en órdenes de magnitud de miles o millones de documentos o cuando los datos exceden la memoria RAM; este ensayo demuestra la **corrección funcional, estabilidad sin duplicados e instrumentación de `p95`**, no un benchmark a escala industrial.
2. **Topología Single-Node sin Latencia de Red Multi-AZ:** Las cifras se obtuvieron en contenedores Docker Compose sobre loopback local (`12 cores`). No incluyen variabilidad por TLS remoto, latencia entre zonas de disponibilidad, replicación síncrona ni contención multi-tenant propios de AWS RDS o clusters MongoDB en producción.
3. **Consumo de RAM en Restauración por JSON:** Tanto `recuperar_desde_fixture` como el ensayo de restauración cargan el archivo JSON completo en memoria antes de ejecutar `bulk_write`. Respaldos mayores a la memoria disponible requerirían lectura por lotes en streaming.
4. **Cobertura de `sanitize_payload`:** El enmascaramiento opera recursivamente sobre llaves definidas en `AUDIT_MASKED_FIELDS` (`password`, `token`, `secret`, `api_key`, `credential`, `auth`, `passwd`, `pwd`). No realiza inspección semántica ni regex sobre cadenas de texto arbitrarias dentro de campos no sensibles (por ejemplo, si un usuario pegara un token dentro de un campo llamado `notes`).
5. **Alcance de Revocación de Sesiones (`killAllSessions`):** En MongoDB, el comando `killAllSessions` es *best-effort* y exige privilegios administrativos; el bloqueo efectivo de aplicación se apoya en la bandera `is_blocked` en `user_profiles` y debe complementarse en AWS con Security Groups, IAM y rotación periódica de credenciales.
