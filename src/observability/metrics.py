"""
Métricas de observabilidad del pipeline (Semana 21).

Lee las fuentes que ya genera la plataforma y calcula indicadores, SLA y
tablas para el dashboard. No depende de Streamlit.

Fuentes:
- data/observability/pipeline_runs.jsonl: corridas del DAG (callbacks).
- data/observability/alerts.jsonl: alertas de tareas y corridas fallidas.
- data/quality/quality_results.jsonl: controles de calidad de Silver y Gold.
- Historial de Delta Lake de cada tabla Bronze, Silver y Gold.

SLA:
- Duración de una corrida con datos <= 15 minutos.
- Latencia de entrega (peor caso) <= 20 minutos: espera máxima hasta la
  siguiente corrida programada (5 minutos) + duración de la corrida que
  procesó el cambio y validó Gold.
- Tasa de éxito de las corridas de los últimos 7 días >= 95%.
- Controles de calidad aprobados en la última validación de cada capa = 100%.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from deltalake import DeltaTable


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA = PROJECT_ROOT / "data"
RUNS_PATH = DATA / "observability" / "pipeline_runs.jsonl"
ALERTS_PATH = DATA / "observability" / "alerts.jsonl"
QUALITY_PATH = DATA / "quality" / "quality_results.jsonl"
LAYERS = ("bronze", "silver", "gold")

SCHEDULE_MINUTES = 5
SLA_RUN_MINUTES = 15
SLA_LATENCY_MINUTES = 20
SLA_SUCCESS_RATE = 0.95
SLA_QUALITY_RATE = 1.0

# Datasets de prueba que no son parte del pipeline.
_TEST_DATASETS = {"test_dataset"}


@dataclass
class Overview:
    runs_24h: int
    processed_24h: int
    success_rate_7d: float | None
    runs_7d: int
    last_run_time: datetime | None
    last_run_state: str | None
    last_processed_time: datetime | None
    last_processed_minutes: float | None
    latency_minutes: float | None
    quality_rate: float | None
    alerts_24h: int


# ============================================================
# LOADERS
# ============================================================

def _load_jsonl(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return pd.DataFrame(rows)


def load_runs() -> pd.DataFrame:
    runs = _load_jsonl(RUNS_PATH)
    if runs.empty:
        return runs
    for column in ("start_time", "end_time"):
        runs[column] = pd.to_datetime(runs[column], utc=True, errors="coerce", format="ISO8601")
    runs = runs.drop_duplicates("run_id", keep="last").sort_values("start_time")
    return runs.reset_index(drop=True)


def load_alerts() -> pd.DataFrame:
    alerts = _load_jsonl(ALERTS_PATH)
    if alerts.empty:
        return alerts
    alerts["created_at"] = pd.to_datetime(alerts["created_at"], utc=True, errors="coerce", format="ISO8601")
    return alerts.sort_values("created_at", ascending=False).reset_index(drop=True)


def load_quality() -> pd.DataFrame:
    quality = _load_jsonl(QUALITY_PATH)
    if quality.empty:
        return quality
    quality = quality[~quality["dataset"].isin(_TEST_DATASETS)].copy()
    quality["checked_at"] = pd.to_datetime(quality["checked_at"], utc=True, errors="coerce", format="ISO8601")
    quality["layer"] = quality["dataset"].map(lambda d: "gold" if d == "gold" else "silver")
    return quality


# ============================================================
# QUALITY
# ============================================================

def quality_by_run(quality: pd.DataFrame) -> pd.DataFrame:
    """Un renglón por ejecución de validación: capa, dataset, aprobados y total (sin INFO)."""
    if quality.empty:
        return pd.DataFrame(columns=["quality_run_id", "layer", "dataset", "checked_at", "passed", "total", "pass_rate"])
    checks = quality[quality["status"].isin(["PASS", "FAIL"])]
    grouped = (
        checks.groupby(["quality_run_id", "layer", "dataset"])
        .agg(
            checked_at=("checked_at", "max"),
            passed=("status", lambda s: int((s == "PASS").sum())),
            total=("status", "size"),
        )
        .reset_index()
    )
    grouped["pass_rate"] = grouped["passed"] / grouped["total"]
    return grouped.sort_values("checked_at").reset_index(drop=True)


def latest_quality(quality: pd.DataFrame) -> pd.DataFrame:
    """Última validación de cada dataset."""
    runs = quality_by_run(quality)
    if runs.empty:
        return runs
    return runs.sort_values("checked_at").groupby("dataset").tail(1).sort_values(["layer", "dataset"]).reset_index(drop=True)


def failed_checks(quality: pd.DataFrame) -> pd.DataFrame:
    """Controles que fallaron en la última validación de cada dataset."""
    latest = latest_quality(quality)
    if latest.empty:
        return pd.DataFrame()
    last_ids = set(latest["quality_run_id"])
    failed = quality[(quality["quality_run_id"].isin(last_ids)) & (quality["status"] == "FAIL")]
    return failed[["layer", "dataset", "check_name", "observed_value", "checked_at"]]


# ============================================================
# RUNS
# ============================================================

def last_processed_run(runs: pd.DataFrame) -> pd.Series | None:
    if runs.empty or "processed" not in runs:
        return None
    processed = runs[runs["processed"] == True]  # noqa: E712
    return processed.iloc[-1] if not processed.empty else None


def task_durations(runs: pd.DataFrame) -> pd.DataFrame:
    """Duración de cada tarea en la última corrida con datos, de mayor a menor."""
    run = last_processed_run(runs)
    if run is None or not isinstance(run.get("tasks"), list):
        return pd.DataFrame(columns=["task_id", "layer", "state", "duration_seconds"])
    tasks = pd.DataFrame(run["tasks"])
    tasks = tasks[tasks["duration_seconds"].notna()].copy()

    def layer(task_id: str) -> str:
        for prefix, name in (("bronze", "Bronze"), ("silver", "Silver"), ("validate_silver", "Calidad Silver"),
                             ("validate_user", "Calidad Silver"), ("gold", "Gold"), ("validate_gold", "Calidad Gold")):
            if task_id.startswith(prefix):
                return name
        return "Control"

    tasks["layer"] = tasks["task_id"].map(layer)
    return tasks.sort_values("duration_seconds", ascending=False)[["task_id", "layer", "state", "duration_seconds"]]


# ============================================================
# DELTA TABLES
# ============================================================

def _delta_tables(layer_dir: Path) -> list[Path]:
    """Tablas Delta de una capa, incluidas las anidadas un nivel (p. ej. bronze/economic/cpi)."""
    tables = []
    for child in sorted(p for p in layer_dir.iterdir() if p.is_dir()):
        if (child / "_delta_log").exists():
            tables.append(child)
        else:
            tables.extend(sorted(g for g in child.iterdir() if (g / "_delta_log").exists()))
    return tables


def table_volumes() -> pd.DataFrame:
    """Filas escritas y fecha de la última escritura de cada tabla Delta."""
    rows = []
    for layer in LAYERS:
        layer_dir = DATA / layer
        if not layer_dir.exists():
            continue
        for table_dir in _delta_tables(layer_dir):
            name = table_dir.relative_to(layer_dir).as_posix()
            try:
                last = DeltaTable(str(table_dir)).history(limit=1)[0]
                metrics = last.get("operationMetrics") or {}
                rows.append({
                    "layer": layer.capitalize(),
                    "table": name,
                    "rows": int(metrics.get("numOutputRows", 0) or 0),
                    "version": last.get("version"),
                    "last_write": pd.to_datetime(last.get("timestamp"), unit="ms", utc=True),
                    "operation": last.get("operation"),
                })
            except Exception as error:  # noqa: BLE001 - una tabla ilegible no detiene el panel
                rows.append({"layer": layer.capitalize(), "table": name, "rows": None,
                             "version": None, "last_write": None, "operation": f"error: {error}"})
    return pd.DataFrame(rows)


# ============================================================
# OVERVIEW AND SLA
# ============================================================

def overview(runs: pd.DataFrame, alerts: pd.DataFrame, quality: pd.DataFrame,
             now: datetime | None = None) -> Overview:
    now = now or datetime.now(timezone.utc)
    day_ago, week_ago = now - timedelta(days=1), now - timedelta(days=7)

    runs_24h = runs[runs["start_time"] >= day_ago] if not runs.empty else runs
    runs_7d = runs[runs["start_time"] >= week_ago] if not runs.empty else runs
    success_rate = float((runs_7d["state"] == "success").mean()) if len(runs_7d) else None

    last = runs.iloc[-1] if not runs.empty else None
    processed = last_processed_run(runs)
    processed_minutes = (
        float(processed["duration_seconds"]) / 60 if processed is not None and pd.notna(processed["duration_seconds"]) else None
    )

    latest = latest_quality(quality)
    quality_rate = float(latest["passed"].sum() / latest["total"].sum()) if not latest.empty else None

    alerts_24h = int((alerts["created_at"] >= day_ago).sum()) if not alerts.empty else 0

    return Overview(
        runs_24h=len(runs_24h),
        processed_24h=int(runs_24h["processed"].sum()) if len(runs_24h) else 0,
        success_rate_7d=success_rate,
        runs_7d=len(runs_7d),
        last_run_time=last["end_time"].to_pydatetime() if last is not None and pd.notna(last["end_time"]) else None,
        last_run_state=str(last["state"]) if last is not None else None,
        last_processed_time=processed["end_time"].to_pydatetime() if processed is not None else None,
        last_processed_minutes=processed_minutes,
        latency_minutes=(SCHEDULE_MINUTES + processed_minutes) if processed_minutes is not None else None,
        quality_rate=quality_rate,
        alerts_24h=alerts_24h,
    )


def sla_table(ov: Overview) -> pd.DataFrame:
    """Cumplimiento de cada SLA con su valor actual."""

    def row(name, target, value, ok, detail):
        status = "Sin datos" if ok is None else ("Cumple" if ok else "No cumple")
        return {"SLA": name, "Meta": target, "Valor actual": value, "Estado": status, "Detalle": detail}

    run_ok = None if ov.last_processed_minutes is None else ov.last_processed_minutes <= SLA_RUN_MINUTES
    lat_ok = None if ov.latency_minutes is None else ov.latency_minutes <= SLA_LATENCY_MINUTES
    rate_ok = None if ov.success_rate_7d is None else ov.success_rate_7d >= SLA_SUCCESS_RATE
    qual_ok = None if ov.quality_rate is None else ov.quality_rate >= SLA_QUALITY_RATE

    return pd.DataFrame([
        row("Duración de una corrida con datos", f"≤ {SLA_RUN_MINUTES} min",
            f"{ov.last_processed_minutes:.1f} min" if ov.last_processed_minutes is not None else "—",
            run_ok, "Última corrida que procesó cambios en Raw."),
        row("Latencia de entrega del dato (peor caso)", f"≤ {SLA_LATENCY_MINUTES} min",
            f"{ov.latency_minutes:.1f} min" if ov.latency_minutes is not None else "—",
            lat_ok, f"Espera máxima del horario ({SCHEDULE_MINUTES} min) + duración de la corrida."),
        row("Tasa de éxito de corridas (7 días)", f"≥ {SLA_SUCCESS_RATE:.0%}",
            f"{ov.success_rate_7d:.1%} de {ov.runs_7d}" if ov.success_rate_7d is not None else "—",
            rate_ok, "Incluye corridas sin cambios en Raw."),
        row("Controles de calidad aprobados", f"{SLA_QUALITY_RATE:.0%}",
            f"{ov.quality_rate:.1%}" if ov.quality_rate is not None else "—",
            qual_ok, "Última validación de cada dataset (Silver y Gold)."),
    ])
