"""
Observabilidad del pipeline (Semana 21).

Callbacks de Airflow que registran, al terminar cada corrida del DAG:
- data/observability/pipeline_runs.jsonl: una línea por corrida, con su
  estado, duración, si procesó datos o se saltó por "sin cambios", y el
  detalle de cada tarea (solo en corridas que procesaron datos o fallaron).
- data/observability/alerts.jsonl: una alerta por cada tarea que falla
  después de agotar sus reintentos y por cada corrida fallida. También se
  escribe en el log de Airflow con nivel ERROR.

Se usan archivos JSON Lines (como pipeline_audit.jsonl y
quality_results.jsonl) para que el dashboard los lea sin dependencias
nuevas ni credenciales de la base de datos de Airflow.

Historial: ejecutado como script dentro del contenedor del scheduler,
carga las corridas pasadas desde la base de datos de Airflow sin duplicar:

    docker exec smart-finance-airflow-scheduler python /opt/airflow/dags/observability.py --backfill
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


OBSERVABILITY_DIR = Path(os.environ.get("SFC_OBSERVABILITY_DIR", "/opt/project/data/observability"))
RUNS_PATH = OBSERVABILITY_DIR / "pipeline_runs.jsonl"
ALERTS_PATH = OBSERVABILITY_DIR / "alerts.jsonl"

# Tarea que indica si la corrida procesó datos: si se omitió, no hubo cambios en Raw.
PROCESSING_MARKER_TASK = "bronze_users"

log = logging.getLogger("smart_finance.observability")


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def build_run_record(dag_run) -> dict:
    """Resumen de una corrida y de sus tareas."""
    task_instances = dag_run.get_task_instances()
    states = {ti.task_id: ti.state for ti in task_instances}

    marker = states.get(PROCESSING_MARKER_TASK)
    processed = marker not in (None, "skipped")
    failed_tasks = sorted(
        ti.task_id for ti in task_instances if ti.state in ("failed", "upstream_failed")
    )

    start, end = dag_run.start_date, dag_run.end_date
    record = {
        "dag_id": dag_run.dag_id,
        "run_id": dag_run.run_id,
        "run_type": str(dag_run.run_type),
        "state": str(dag_run.state),
        "processed": processed,
        "start_time": _iso(start),
        "end_time": _iso(end),
        "duration_seconds": round((end - start).total_seconds(), 1) if start and end else None,
        "failed_tasks": failed_tasks,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }

    # Detalle por tarea solo cuando aporta: corridas con proceso o con fallas.
    if processed or failed_tasks:
        record["tasks"] = [
            {
                "task_id": ti.task_id,
                "state": str(ti.state),
                "duration_seconds": round(ti.duration, 1) if ti.duration is not None else None,
                "try_number": ti.try_number,
                "start_time": _iso(ti.start_date),
                "end_time": _iso(ti.end_date),
            }
            for ti in sorted(task_instances, key=lambda t: (t.start_date is None, t.start_date or 0))
        ]

    return record


def _safe(callback):
    """Un error de observabilidad nunca debe afectar al pipeline."""
    def wrapper(context):
        try:
            callback(context)
        except Exception:  # noqa: BLE001
            log.exception("Observability callback failed")
    wrapper.__name__ = callback.__name__
    return wrapper


@_safe
def on_dag_success(context) -> None:
    _append(RUNS_PATH, build_run_record(context["dag_run"]))


@_safe
def on_dag_failure(context) -> None:
    dag_run = context["dag_run"]
    record = build_run_record(dag_run)
    _append(RUNS_PATH, record)

    alert = {
        "level": "CRITICAL",
        "type": "dag_run_failed",
        "dag_id": dag_run.dag_id,
        "run_id": dag_run.run_id,
        "failed_tasks": record["failed_tasks"],
        "message": (
            f"La corrida {dag_run.run_id} falló. Tareas con error: "
            f"{', '.join(record['failed_tasks']) or 'sin detalle'}. "
            "Los archivos Raw no se marcaron como procesados; se reintentará en la siguiente corrida."
        ),
        "reason": str(context.get("reason") or ""),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _append(ALERTS_PATH, alert)
    log.error("PIPELINE ALERT: %s", alert["message"])


@_safe
def on_task_failure(context) -> None:
    ti = context["task_instance"]
    exception = context.get("exception")
    alert = {
        "level": "ERROR",
        "type": "task_failed",
        "dag_id": ti.dag_id,
        "run_id": ti.run_id,
        "task_id": ti.task_id,
        "try_number": ti.try_number,
        "message": f"La tarea {ti.task_id} falló después de {ti.try_number} intento(s).",
        "error": str(exception)[:500] if exception else "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _append(ALERTS_PATH, alert)
    log.error("TASK ALERT: %s | %s", alert["message"], alert["error"])


def backfill(dag_id: str = "smart_finance_end_to_end_pipeline") -> int:
    """Carga corridas terminadas desde la base de datos de Airflow, sin duplicar."""
    from airflow.models import DagRun
    from airflow.utils.session import create_session
    from airflow.utils.state import DagRunState

    existing = set()
    if RUNS_PATH.exists():
        with RUNS_PATH.open(encoding="utf-8") as handle:
            existing = {json.loads(line)["run_id"] for line in handle if line.strip()}

    written = 0
    with create_session() as session:
        runs = (
            session.query(DagRun)
            .filter(DagRun.dag_id == dag_id)
            .filter(DagRun.state.in_([DagRunState.SUCCESS, DagRunState.FAILED]))
            .order_by(DagRun.start_date)
            .all()
        )
        for dag_run in runs:
            if dag_run.run_id in existing:
                continue
            record = build_run_record(dag_run)
            record["backfilled"] = True
            _append(RUNS_PATH, record)
            written += 1
    return written


if __name__ == "__main__":
    if "--backfill" in sys.argv:
        count = backfill()
        print(f"Backfill complete: {count} runs written to {RUNS_PATH}")
    else:
        print(__doc__)
