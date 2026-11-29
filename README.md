# CDRL — Cloud Data Reliability Lab (Equipo 7)

Repositorio del proyecto **Cloud Data Reliability Lab (CDRL)** para la asignatura **Bases de datos en la nube**, integrando almacenamiento relacional (**PostgreSQL**) y documental (**MongoDB**) con migraciones idempotentes, control de acceso RBAC, auditoría sanitizada, paginación estable y ensayo operativo integral.

## Arquitectura Integrada (Hitos M01–M12)

- **PostgreSQL (M01–M03):** Esquema relacional con llaves foráneas e invariantes (`db/migrations/01-init.sql`, `02-relational-model.sql`), carga idempotente (`db/seed/02-seed.sql`), consultas parametrizadas (`src/queries/queries.py`) y roles de menor privilegio (`db/migrations/00-roles.sh`) con vista segura `telemetry_operator_view`.
- **MongoDB (M04–M09):** Colección `eventos_operativos` con validador `$jsonSchema` (`src/init_mongo.py`), recuperación idempotente tras pérdida controlada (`src/m06_recovery.py`), evolución compatible *Expand & Contract* `v1 <-> v2` con rollback (`src/m07_migration.py`), paginación estable por cursores sin `.skip()` y benchmark `p50`/`p95` (`src/m08_pagination.py`, `src/m08_benchmark.py`), y RBAC + auditoría enmascarada + remediación ante abusos (`src/m09_security.py`).
- **Ensayo Operativo Integral, Runbook y Release (M12 — Semana 12):** Orquestador `src/m12_operational_drill.py` integrado en `src/main.py` y `Makefile`, acompañado de fixtures 100 % sintéticos (`fixtures/m12_operational_drill.json`), pruebas (`tests/test_m12_operational_drill.py`), reporte JSON en `artifacts/m12_operational_drill.json`, runbook en [ADR-012-ensayo-operativo-runbook.md](docs/ADR-012-ensayo-operativo-runbook.md) y evidencia en [m12-ensayo-operativo.json](evidence/m12-ensayo-operativo.json).

## Guía Rápida para Terceros (`make setup && make verify && make run`)

Requisitos previos: Docker y Docker Compose (o variables de entorno hacia **AWS Academy Learner Lab** si está habilitado), Python 3.10+ y `make`.

```bash
# 1. Levantar infraestructura, roles, esquemas, entorno Python y datos iniciales
make setup

# 2. Ejecutar todas las pruebas automatizadas (50 tests) y generar artefactos XML/JSON
make verify

# 3. Ejecutar la ruta crítica completa, ensayo operativo M12 (Semana 12) y comprobación de rollback
make run
```

> **Seguridad y Entorno:** Nunca versiones `.env`, credenciales reales, tokens ni cadenas de conexión. Usa `.env.example` como plantilla con valores sintéticos o inyecta variables de entorno en tiempo de ejecución.

## Documentación, Runbook y Evidencia

- **Runbook operativo (diagnóstico, recuperación y rollback), trazabilidad y límites:** [docs/ADR-012-ensayo-operativo-runbook.md](docs/ADR-012-ensayo-operativo-runbook.md)
- **ADRs históricos (M00–M09):** `docs/ADR-000-starter-base.md` a `docs/ADR-009-seguridad.md`
- **Artefactos generados por `make verify` / `make run`:**
  - `artifacts/m12_operational_drill.json` (reporte machine-readable del ensayo operativo)
  - `artifacts/test_results.xml`, `artifacts/m07_tests.xml`, `artifacts/m09_tests.xml`, `artifacts/m12_tests.xml`
  - `artifacts/recovery_metrics.txt`
- **Evidencia del hito (Semana 12 — M12):** `evidence/m12-ensayo-operativo.json`
