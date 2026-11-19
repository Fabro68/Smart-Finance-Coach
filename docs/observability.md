# Smart Finance Coach
## Semana 21 — Observabilidad del Pipeline

### 1. Objetivo

Dar al equipo de Data Engineering visibilidad sobre la operación de la plataforma: si el pipeline corre, cuánto tarda, dónde están los cuellos de botella, si cumple sus acuerdos de nivel de servicio (SLA), cuántos datos procesa, si los datos pasan sus controles de calidad y si ocurrió alguna falla.

Cubre el entregable de la propuesta "Dashboard de Observabilidad y Calidad Operativa":

| Lo que pide la propuesta | Cómo se cubre |
|---|---|
| Tiempo de ejecución de los jobs de Spark | Duración de cada tarea, registrada por callbacks de Airflow |
| Tasas de éxito y error de las mallas en Airflow | Estado de cada corrida del DAG |
| Cumplimiento de SLA de entrega del dato | Tabla de 4 SLA con su valor actual |
| Volumen de datos procesados | Filas escritas por tabla, del historial de Delta Lake |
| Porcentaje de registros que fallaron las pruebas de calidad | Controles aprobados por validación, en Silver y Gold |
| Estado de las tablas | Versión y fecha de última escritura de cada tabla Delta |
| Alertas automáticas en caso de fallo mediante logs | Alertas en archivo y en el log de Airflow, mostradas en el dashboard |

---

### 2. Arquitectura

```text
Airflow (DAG cada 5 min)
   ├─ on_success_callback / on_failure_callback ──► data/observability/pipeline_runs.jsonl
   └─ on_failure_callback por tarea ───────────────► data/observability/alerts.jsonl + log ERROR

Validadores Silver y Gold ─────────────────────────► data/quality/quality_results.jsonl
Jobs Bronze, Silver y Gold (Delta Lake) ───────────► historial _delta_log de cada tabla

                                   src/observability/metrics.py
                                              │
                         Dashboard › Monitoreo técnico › Observabilidad
```

| Módulo | Responsabilidad |
|---|---|
| `dags/observability.py` | Callbacks de Airflow: métricas de cada corrida, alertas y carga del historial |
| `src/analytics/validate_gold_layer.py` | Ahora también registra sus 31 controles en `quality_results.jsonl` |
| `src/observability/metrics.py` | Lectura de las fuentes, indicadores, SLA, duración de tareas, volumen y calidad |
| `src/dashboard/observability_page.py` | Pestaña "Observabilidad" del dashboard |

**Decisión de diseño.** Las métricas de Airflow se recolectan con callbacks del propio DAG y se guardan en archivos JSON Lines, el mismo formato que ya usaban la auditoría y la calidad. Así el dashboard no necesita dependencias nuevas ni credenciales de la base de datos de Airflow.

---

### 3. Registro de corridas

Al terminar cada corrida, con éxito o con fallo, se escribe una línea en `pipeline_runs.jsonl`:

| Campo | Descripción |
|---|---|
| `run_id`, `run_type`, `state` | Identificador, tipo (programada o manual) y estado final |
| `processed` | `true` si la corrida procesó datos; `false` si se detuvo porque no hubo cambios en Raw (la tarea `bronze_users` quedó omitida) |
| `start_time`, `end_time`, `duration_seconds` | Inicio, fin y duración |
| `failed_tasks` | Tareas que fallaron |
| `tasks` | Detalle por tarea (estado, duración, intentos), solo en corridas que procesaron datos o fallaron, para que el archivo no crezca con las corridas sin cambios |

**Historial.** Un script carga las corridas pasadas desde la base de datos de Airflow sin duplicar:

```powershell
docker exec smart-finance-airflow-scheduler python /opt/airflow/dags/observability.py --backfill
```

Se cargaron 128 corridas: 1 que procesó datos (la corrida completa del 11 de noviembre, 567.8 s) y 127 sin cambios (1 a 3 s cada una), todas exitosas.

---

### 4. Alertas

| Evento | Nivel | Contenido |
|---|---|---|
| Una tarea falla después de agotar sus reintentos | `ERROR` | Tarea, intentos y mensaje de error |
| Una corrida termina en fallo | `CRITICAL` | Tareas con error y aviso de que los archivos Raw se reprocesarán en la siguiente corrida |

Cada alerta se escribe en `alerts.jsonl` y en el log de Airflow (`TASK ALERT` / `PIPELINE ALERT`). El dashboard muestra un aviso destacado si hubo alertas en las últimas 24 horas.

**Protección.** Los callbacks están envueltos de modo que un error en la observabilidad se registra en el log, pero nunca hace fallar al pipeline.

No se configuró envío por correo ni mensajería: la propuesta pide alertas mediante logs de sistema, y el proyecto corre en local.

---

### 5. SLA

| SLA | Meta | Definición |
|---|---|---|
| Duración de una corrida con datos | ≤ 15 min | Duración de la última corrida que procesó cambios en Raw |
| Latencia de entrega del dato (peor caso) | ≤ 20 min | Espera máxima hasta la siguiente corrida programada (5 min) + duración de la corrida que procesó el cambio y validó Gold |
| Tasa de éxito de corridas | ≥ 95% (7 días) | Corridas exitosas entre corridas totales, incluidas las que no encontraron cambios |
| Controles de calidad aprobados | 100% | Última validación de cada dataset de Silver y Gold |

**Estado actual:**

| SLA | Valor | Estado |
|---|---|---|
| Duración de una corrida con datos | 9.5 min | Cumple |
| Latencia de entrega (peor caso) | 14.5 min | Cumple |
| Tasa de éxito (7 días) | 100% de 28 corridas | Cumple |
| Controles de calidad aprobados | 100% (87 controles en 6 datasets) | Cumple |

---

### 6. Dashboard

Vista **Monitoreo técnico › Observabilidad**, primera pestaña (las pestañas anteriores de Pipeline, Calidad y Auditoría se conservan):

1. **Alertas:** aviso en rojo con las alertas de las últimas 24 horas, o "Sin alertas".
2. **Indicadores:** éxito de corridas (7 días), corridas en 24 horas, duración de la última corrida con datos, latencia de entrega y controles de calidad aprobados.
3. **Cumplimiento de SLA:** las 4 metas con su valor actual y estado.
4. **Duración por tarea** de la última corrida con datos, por etapa.
5. **Corridas de los últimos 7 días** por día: procesó datos, sin cambios o fallida.
6. **Calidad de datos:** última validación de cada dataset, controles fallidos y evolución en el tiempo.
7. **Volumen por tabla:** filas escritas, versión y fecha de última escritura de las 15 tablas Delta.

Las fechas se muestran en hora del centro de México.

---

### 7. Hallazgo: el arranque de Spark domina el tiempo

En la última corrida con datos, las 22 tareas de Spark tardaron entre 41 y 112 segundos, aunque procesan desde 27 hasta 255 mil filas. Tablas de 27 filas tardan casi lo mismo que tablas de 255 mil, lo que indica que **la mayor parte del tiempo es el arranque de Spark en cada tarea** (iniciar la JVM y resolver el paquete de Delta Lake en cada `spark-submit`), no el procesamiento de datos.

Es el principal punto a optimizar en la Semana 22 (hardening). Opciones a evaluar: reutilizar una sesión de Spark para varias tareas, dejar el paquete de Delta Lake preinstalado en la imagen en lugar de resolverlo en cada ejecución, o agrupar tareas pequeñas.

---

### 8. Verificación

| Prueba | Resultado |
|---|---|
| Airflow carga el DAG con los callbacks | Sin errores de importación; callbacks registrados en las 24 tareas |
| Carga del historial | 128 corridas, sin duplicados |
| Callback en una corrida real | La corrida programada siguiente quedó registrada automáticamente |
| Alertas | Se simuló una tarea y una corrida fallidas: se generaron las alertas `ERROR` y `CRITICAL` y quedaron en el log |
| Protección | Un error forzado en un callback se registró sin propagarse |
| Validación de Gold | 31/31; sus 31 controles quedaron registrados |
| Dashboard | Prueba automática con `streamlit.testing.AppTest` sin excepciones |

---

### 9. Limitaciones

1. **Volumen por tabla:** se muestra el de la última escritura; el historial de volúmenes por corrida queda en el `_delta_log` de cada tabla, pero no se grafica.
2. **Latencia estimada en el peor caso:** no se registra el momento exacto en que cambia un archivo Raw.
3. **Pocas corridas con datos:** los archivos Raw cambian poco, así que la mayoría de las corridas son "sin cambios". Las métricas de duración se basan en una sola corrida completa.
4. **Alertas solo locales:** en archivo, log y dashboard; no hay notificaciones por correo.
5. **Auditoría parcial:** `pipeline_audit.jsonl` solo lo escriben los jobs de Silver; las duraciones de Bronze y Gold se obtienen de Airflow.
