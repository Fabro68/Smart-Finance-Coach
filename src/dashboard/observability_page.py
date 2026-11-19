"""
Pestaña "Observabilidad" de la vista Monitoreo técnico (Semana 21).

Panel para el equipo de Data Engineering: alertas, indicadores del pipeline,
cumplimiento de SLA, duración de tareas, volumen por tabla y calidad en el
tiempo. Los cálculos viven en src/observability/metrics.py.
"""

import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "src"))

from observability import metrics  # noqa: E402


LOCAL_TZ = "America/Mexico_City"
STATUS_ICONS = {"Cumple": "✅ Cumple", "No cumple": "❌ No cumple", "Sin datos": "➖ Sin datos"}
LAYER_ORDER = ["Control", "Bronze", "Silver", "Calidad Silver", "Gold", "Calidad Gold"]


def _local(ts) -> str:
    if ts is None or pd.isna(ts):
        return "—"
    return pd.Timestamp(ts).tz_convert(LOCAL_TZ).strftime("%d/%m/%Y %H:%M")


@st.cache_data(ttl=60, show_spinner=False)
def _load():
    return metrics.load_runs(), metrics.load_alerts(), metrics.load_quality(), metrics.table_volumes()


def _alerts_section(alerts: pd.DataFrame, overview):
    if overview.alerts_24h:
        recent = alerts[alerts["created_at"] >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)]
        st.error(f"🚨 {overview.alerts_24h} alerta(s) en las últimas 24 horas")
        for _, alert in recent.head(5).iterrows():
            detail = f" · Error: {alert['error']}" if isinstance(alert.get("error"), str) and alert.get("error") else ""
            st.markdown(f"- **{alert['level']}** · {_local(alert['created_at'])} · {alert['message']}{detail}")
    else:
        st.success("✅ Sin alertas en las últimas 24 horas")


def _overview_section(ov):
    c = st.columns(5)
    c[0].metric("Éxito de corridas (7 días)",
                f"{ov.success_rate_7d:.0%}" if ov.success_rate_7d is not None else "—",
                help=f"{ov.runs_7d} corridas en los últimos 7 días, incluidas las que no encontraron cambios.",
                border=True)
    c[1].metric("Corridas (24 h)", ov.runs_24h,
                help=f"{ov.processed_24h} procesaron datos; el resto no encontró cambios en Raw.",
                border=True)
    c[2].metric("Última corrida con datos",
                f"{ov.last_processed_minutes:.1f} min" if ov.last_processed_minutes is not None else "—",
                help=f"Terminó el {_local(ov.last_processed_time)} (hora del centro de México).",
                border=True)
    c[3].metric("Latencia de entrega (peor caso)",
                f"{ov.latency_minutes:.1f} min" if ov.latency_minutes is not None else "—",
                help=f"Espera máxima del horario ({metrics.SCHEDULE_MINUTES} min) + duración de la corrida.",
                border=True)
    c[4].metric("Controles de calidad aprobados",
                f"{ov.quality_rate:.0%}" if ov.quality_rate is not None else "—",
                help="Última validación de cada dataset de Silver y Gold.",
                border=True)
    st.caption(
        f"Última corrida del DAG: {_local(ov.last_run_time)} ({ov.last_run_state or '—'}). "
        f"El DAG corre cada {metrics.SCHEDULE_MINUTES} minutos y solo procesa cuando cambia un archivo Raw."
    )


def _sla_section(ov):
    st.markdown("#### Cumplimiento de SLA")
    sla = metrics.sla_table(ov)
    sla["Estado"] = sla["Estado"].map(STATUS_ICONS)
    st.dataframe(sla, hide_index=True, width="stretch")


def _tasks_section(runs: pd.DataFrame):
    st.markdown("#### Duración por tarea (última corrida con datos)")
    tasks = metrics.task_durations(runs)
    if tasks.empty:
        st.info("Todavía no hay una corrida con datos registrada.")
        return

    chart = (
        alt.Chart(tasks)
        .mark_bar()
        .encode(
            x=alt.X("duration_seconds:Q", title="Segundos"),
            y=alt.Y("task_id:N", sort="-x", title=None),
            color=alt.Color("layer:N", title="Etapa", sort=LAYER_ORDER),
            tooltip=[
                alt.Tooltip("task_id:N", title="Tarea"),
                alt.Tooltip("layer:N", title="Etapa"),
                alt.Tooltip("duration_seconds:Q", title="Segundos", format=".1f"),
                alt.Tooltip("state:N", title="Estado"),
            ],
        )
        .properties(height=max(320, 22 * len(tasks)))
    )
    st.altair_chart(chart, width="stretch")

    spark = tasks[tasks["layer"] != "Control"]["duration_seconds"]
    st.caption(
        f"Las {len(spark)} tareas de Spark tardaron entre {spark.min():.0f} y {spark.max():.0f} segundos, "
        "aunque procesan desde 27 hasta 255 mil filas: la mayor parte del tiempo es el arranque de Spark "
        "en cada tarea, no el procesamiento. Es el principal punto a optimizar."
    )


def _runs_section(runs: pd.DataFrame):
    st.markdown("#### Corridas de los últimos 7 días")
    if runs.empty:
        st.info("Sin corridas registradas.")
        return
    recent = runs[runs["start_time"] >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=7)].copy()
    if recent.empty:
        st.info("Sin corridas en los últimos 7 días.")
        return
    recent["día"] = recent["start_time"].dt.tz_convert(LOCAL_TZ).dt.strftime("%Y-%m-%d")
    recent["resultado"] = recent.apply(
        lambda r: "Fallida" if r["state"] != "success" else ("Procesó datos" if r["processed"] else "Sin cambios"),
        axis=1,
    )
    daily = recent.groupby(["día", "resultado"]).size().reset_index(name="corridas")
    chart = (
        alt.Chart(daily)
        .mark_bar()
        .encode(
            x=alt.X("día:N", title=None),
            y=alt.Y("corridas:Q", title="Corridas"),
            color=alt.Color(
                "resultado:N", title="Resultado",
                scale=alt.Scale(domain=["Procesó datos", "Sin cambios", "Fallida"],
                                range=["#2E7D5B", "#A9B2BE", "#C8601F"]),
            ),
            tooltip=["día:N", "resultado:N", "corridas:Q"],
        )
        .properties(height=260)
    )
    st.altair_chart(chart, width="stretch")


def _volumes_section(volumes: pd.DataFrame):
    st.markdown("#### Volumen por tabla (última escritura en Delta Lake)")
    if volumes.empty:
        st.info("No se encontraron tablas Delta.")
        return
    table = volumes.copy()
    table["last_write"] = table["last_write"].map(_local)
    table = table.rename(columns={
        "layer": "Capa", "table": "Tabla", "rows": "Filas escritas",
        "version": "Versión", "last_write": "Última escritura", "operation": "Operación",
    })
    st.dataframe(table, hide_index=True, width="stretch")
    st.caption("Leído del historial de Delta Lake (operationMetrics.numOutputRows), sin modificar los jobs.")


def _quality_section(quality: pd.DataFrame):
    st.markdown("#### Calidad de datos")
    latest = metrics.latest_quality(quality)
    if latest.empty:
        st.info("Sin resultados de calidad.")
        return

    view = latest.copy()
    view["Resultado"] = view.apply(lambda r: f"{r['passed']}/{r['total']}", axis=1)
    view["Estado"] = view["pass_rate"].map(lambda p: "✅ Aprobado" if p >= 1 else "❌ Con fallas")
    view["Validado"] = view["checked_at"].map(_local)
    st.dataframe(
        view[["layer", "dataset", "Resultado", "Estado", "Validado"]].rename(
            columns={"layer": "Capa", "dataset": "Dataset"}),
        hide_index=True, width="stretch",
    )

    failed = metrics.failed_checks(quality)
    if not failed.empty:
        st.warning(f"{len(failed)} control(es) fallaron en la última validación:")
        st.dataframe(failed, hide_index=True, width="stretch")

    history = metrics.quality_by_run(quality)
    chart = (
        alt.Chart(history)
        .mark_line(point=True)
        .encode(
            x=alt.X("checked_at:T", title="Fecha de validación"),
            y=alt.Y("pass_rate:Q", title="Controles aprobados", axis=alt.Axis(format="%"),
                    scale=alt.Scale(domain=[0, 1])),
            color=alt.Color("dataset:N", title="Dataset"),
            tooltip=[
                alt.Tooltip("dataset:N", title="Dataset"),
                alt.Tooltip("checked_at:T", title="Fecha", format="%d/%m/%Y %H:%M"),
                alt.Tooltip("passed:Q", title="Aprobados"),
                alt.Tooltip("total:Q", title="Total"),
            ],
        )
        .properties(height=260)
    )
    st.altair_chart(chart, width="stretch")


def render_observability():
    runs, alerts, quality, volumes = _load()
    ov = metrics.overview(runs, alerts, quality)

    _alerts_section(alerts, ov)
    _overview_section(ov)
    _sla_section(ov)

    left, right = st.columns(2)
    with left:
        _tasks_section(runs)
    with right:
        _runs_section(runs)
        _quality_section(quality)

    _volumes_section(volumes)
