import io
import re
import hashlib
import calendar
import time
from datetime import datetime

import pandas as pd
import streamlit as st
import gspread
import plotly.express as px
import plotly.graph_objects as go

# ============================================================
# CONFIGURACIÓN GENERAL
# ============================================================

SPREADSHEET_ID = "1gNq2nuNGfogcgcq7gsIqmQ5BZmMuWiSgAbDLpytJTIY"
HOJA_ORIGEN = "CONSOLIDADO_GENERAL"
CACHE_TTL = 30 * 60


# Metas mensuales fijas por unidad de negocio.
METAS_MENSUALES = {
    "huanuco": 222740.69,
    "pasco": 99824.36,
    "tingo maria": 100687.27,
}


def normalizar_texto(valor):
    """Normaliza tildes, espacios y mayúsculas para comparar unidades."""
    texto = str(valor).strip().lower()
    return (
        texto.replace("á", "a")
        .replace("é", "e")
        .replace("í", "i")
        .replace("ó", "o")
        .replace("ú", "u")
        .replace("ñ", "n")
    )

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

COLUMNAS = [
    "unidad_negocio",
    "periodo",
    "fecha",
    "suministro",
    "cuadrilla",
    "zona",
    "codigo",
    "cantidad",
    "actividad",
    "costo_unitario",
    "costo_total",
    "proceso",
    "hoja_origen",
    "archivo_origen",
]

ESTILO_ETIQUETA_COSTO = dict(
    size=11,
    family="Arial, sans-serif",
)


@st.cache_resource
def estado_cache_sheets():
    """Conserva la última lectura correcta mientras viva el proceso."""
    return {"valores": None, "actualizado": None}


def es_error_cuota_google(error):
    texto = str(error).lower()
    return (
        "429" in texto
        or "quota exceeded" in texto
        or "read requests per minute" in texto
        or "rate limit" in texto
    )


def leer_google_sheets_con_reintentos():
    """
    Lee la hoja con reintentos limitados ante cuotas temporales.
    Si Google mantiene el límite, reutiliza la última lectura correcta.
    """
    estado = estado_cache_sheets()
    cliente = gspread.service_account_from_dict(
        dict(st.secrets["gcp_service_account"]), scopes=SCOPES
    )
    ultimo_error = None

    for espera in (0, 5, 12):
        if espera:
            time.sleep(espera)
        try:
            hoja = cliente.open_by_key(SPREADSHEET_ID).worksheet(HOJA_ORIGEN)
            valores = hoja.get_all_values()
            if valores:
                estado["valores"] = valores
                estado["actualizado"] = datetime.now()
            return valores
        except Exception as error:
            ultimo_error = error
            if not es_error_cuota_google(error):
                raise

    # No se interrumpe el dashboard si ya existe una lectura correcta.
    if estado.get("valores"):
        st.warning("Google Sheets limitó la lectura. Se muestra la última copia disponible.")
        return estado["valores"]

    raise RuntimeError(
        "Google Sheets está limitando temporalmente las lecturas. "
        "No se pudo obtener una primera copia de los datos. "
        "Espera unos minutos y vuelve a intentarlo."
    ) from ultimo_error


# ============================================================
# FUNCIONES GENERALES
# ============================================================

@st.cache_data(ttl=CACHE_TTL, show_spinner="Procesando producción...")
def cargar_datos():
    """Lee y procesa la hoja CONSOLIDADO_GENERAL."""

    if "gcp_service_account" not in st.secrets:
        raise ValueError(
            "Falta configurar gcp_service_account en los Secrets de Streamlit."
        )

    valores = leer_google_sheets_con_reintentos()

    if not valores:
        raise ValueError(f"La hoja {HOJA_ORIGEN} está vacía.")

    # Normalizar encabezados de Google Sheets
    encabezados = [
        str(col).replace("\ufeff", "").replace("\xa0", " ")
        .strip().lower().replace(" ", "_")
        for col in valores[0]
    ]
    
    # Admitir otras variantes de UnidadNegocio
    encabezados = [
        "unidad_negocio"
        if col in ("unidadnegocio", "unidad_de_negocio")
        else col
        for col in encabezados
    ]
    
    # Validar encabezados duplicados
    if len(encabezados) != len(set(encabezados)):
        st.error(
            f"Hay encabezados duplicados: {encabezados}"
        )
        st.stop()
    
    # Validar columnas obligatorias
    faltantes = [
        col for col in COLUMNAS
        if col not in encabezados
    ]
    
    if faltantes:
        st.error(
            f"Faltan columnas en Google Sheets: {faltantes}"
        )
        st.info(
            f"Encabezados encontrados: {encabezados}"
        )
        st.stop()
    
    # Construir DataFrame
    df = pd.DataFrame(
        valores[1:],
        columns=encabezados
    )
    
    # Respetar orden de columnas
    df = df[COLUMNAS].copy()
    df = df.replace(r"^\s*$", pd.NA, regex=True).dropna(how="all")

    # Mantener las filas con campos de filtro vacíos.
    columnas_filtro = ["unidad_negocio", "periodo", "proceso", "zona", "cuadrilla"]
    df[columnas_filtro] = df[columnas_filtro].fillna("")


    if "fecha" in df.columns:
        df["fecha"] = df["fecha"].astype(str).str.strip()
        df.loc[
            df["fecha"].isin(["", "nan", "None"]),
            "fecha"
        ] = ""

    def convertir_numero(valor):
        if pd.isna(valor):
            return None

        if isinstance(valor, (int, float)):
            return float(valor)

        texto = str(valor).strip().replace(" ", "")
        texto = texto.replace("S/.", "").replace("S/", "").strip()

        if not texto or texto.upper() in {"NAN", "NONE", "-"}:
            return None

        if "," in texto and "." in texto:
            if texto.rfind(",") > texto.rfind("."):
                texto = texto.replace(".", "").replace(",", ".")
            else:
                texto = texto.replace(",", "")
        elif "," in texto:
            texto = texto.replace(",", ".")

        try:
            return float(texto)
        except (ValueError, TypeError):
            return None

    for col in ["cantidad", "costo_unitario", "costo_total"]:
        if col in df.columns:
            df[col] = df[col].apply(convertir_numero)

    if {"cantidad", "costo_unitario", "costo_total"}.issubset(df.columns):
        calculado = df["cantidad"] * df["costo_unitario"]
        df["costo_total"] = calculado.fillna(df["costo_total"]).fillna(0)

    return df.reset_index(drop=True)



# ============================================================
# DATOS Y REPORTES DE MATERIALES
# ============================================================

COLUMNAS_MATERIALES = [
    "unidad_negocio",
    "periodo",
    "fecha",
    "suministro",
    "cuadrilla",
    "zona",
    "material electrocentro",
    "cantidad",
    "material menudos global micha",
    "cantidad menudos",
    "hoja_origen",
]


def convertir_numero_material(valor):
    """Convierte cantidades con coma decimal o punto decimal."""
    if pd.isna(valor):
        return None
    texto = str(valor).strip().replace(" ", "")
    if not texto or texto.upper() in {"NAN", "NONE", "-"}:
        return None
    if "," in texto and "." in texto:
        if texto.rfind(",") > texto.rfind("."):
            texto = texto.replace(".", "").replace(",", ".")
        else:
            texto = texto.replace(",", "")
    elif "," in texto:
        texto = texto.replace(",", ".")
    try:
        return float(texto)
    except (ValueError, TypeError):
        return None


@st.cache_data(ttl=CACHE_TTL, show_spinner="Cargando materiales desde Google Sheets...")
def cargar_materiales():
    """Lee y procesa exclusivamente la pestaña MATERIALES."""
    if "gcp_service_account" not in st.secrets:
        raise ValueError(
            "Falta configurar gcp_service_account en los Secrets de Streamlit."
        )

    cliente = gspread.service_account_from_dict(
        dict(st.secrets["gcp_service_account"]), scopes=SCOPES
    )
    hoja = cliente.open_by_key(SPREADSHEET_ID).worksheet("MATERIALES")
    valores = hoja.get_all_values()

    if not valores:
        raise ValueError("La hoja MATERIALES está vacía.")

    encabezados = [
        str(col).replace("\ufeff", "").replace("\xa0", " ")
        .strip().lower().replace("_", " ")
        for col in valores[0]
    ]
    encabezados = [re.sub(r"\s+", " ", col) for col in encabezados]

    # Aceptar encabezados con guion bajo o espacios, conservando los nombres
    # de salida solicitados en el reporte.
    equivalencias = {
        "unidad negocio": "unidad_negocio",
        "unidad de negocio": "unidad_negocio",
        "unidad_negocio": "unidad_negocio",
        "material electrocentro": "material electrocentro",
        "material menudos global micha": "material menudos global micha",
        "cantidad menudos": "cantidad menudos",
        "hoja origen": "hoja_origen",
        "hoja_origen": "hoja_origen",
    }
    encabezados = [equivalencias.get(c, c) for c in encabezados]

    faltantes = [c for c in COLUMNAS_MATERIALES if c not in encabezados]
    if faltantes:
        raise ValueError(
            f"Faltan columnas en la hoja MATERIALES: {faltantes}. "
            f"Encabezados encontrados: {encabezados}"
        )

    # Asegurar filas con la misma cantidad de celdas que los encabezados.
    filas = [
        (fila + [""] * len(encabezados))[:len(encabezados)]
        for fila in valores[1:]
    ]
    dfm = pd.DataFrame(filas, columns=encabezados)
    dfm = dfm[COLUMNAS_MATERIALES].copy()
    dfm = dfm.replace(r"^\s*$", pd.NA, regex=True).dropna(how="all")

    for col in [
        "unidad_negocio", "periodo", "suministro", "cuadrilla",
        "zona", "material electrocentro",
        "material menudos global micha", "hoja_origen"
    ]:
        dfm[col] = dfm[col].fillna("").astype(str).str.strip()

    # Mantener periodo y suministro como texto para no perder ceros iniciales.
    dfm["periodo"] = dfm["periodo"].str.replace(r"\.0$", "", regex=True)
    dfm["suministro"] = dfm["suministro"].str.replace(r"\.0$", "", regex=True)
    dfm["fecha"] = pd.to_datetime(
        dfm["fecha"], format="mixed", dayfirst=True, errors="coerce"
    )
    dfm["cantidad"] = dfm["cantidad"].apply(convertir_numero_material)
    dfm["cantidad menudos"] = dfm["cantidad menudos"].apply(convertir_numero_material)

    return dfm.reset_index(drop=True)


def resumen_por_material(df, columna_material, columna_cantidad):
    """Agrupa el consumo por descripción de material."""
    datos = df[df[columna_material].astype(str).str.strip() != ""].copy()
    if datos.empty:
        return pd.DataFrame(columns=["material", "cantidad_total", "registros"])
    resumen = (
        datos.groupby(columna_material, dropna=False)
        .agg(
            cantidad_total=(columna_cantidad, "sum"),
            registros=(columna_cantidad, "size"),
        )
        .reset_index()
        .rename(columns={columna_material: "material"})
        .sort_values("cantidad_total", ascending=False)
    )
    resumen["cantidad_total"] = resumen["cantidad_total"].fillna(0)
    return resumen


def descargar_reporte_materiales(df_detalle, resumen_electro, resumen_menudos):
    """Descarga el detalle y los dos resúmenes en un solo libro Excel."""
    salida = io.BytesIO()
    with pd.ExcelWriter(salida, engine="openpyxl") as writer:
        detalle = df_detalle.copy()
        if "fecha" in detalle.columns:
            detalle["fecha"] = detalle["fecha"].dt.strftime("%Y-%m-%d")
        detalle.to_excel(writer, index=False, sheet_name="Detalle")
        resumen_electro.to_excel(writer, index=False, sheet_name="Electrocentro")
        resumen_menudos.to_excel(writer, index=False, sheet_name="Menudos")
    st.download_button(
        label="📥 Descargar reporte de materiales (Excel)",
        data=salida.getvalue(),
        file_name=f"reporte_materiales_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
        key="descargar_reporte_materiales",
    )


def mostrar_grafico_materiales_paginado(
    datos,
    columna_x,
    columna_y,
    titulo,
    clave,
    titulo_eje_x,
    titulo_eje_y="Cantidad",
    columna_color=None,
    titulo_leyenda=None,
    colores=None,
    etiquetas=None,
    contexto="",
    tamano_pagina=6,
):
    """Muestra un gráfico de barras con un máximo de seis categorías por página."""
    if datos.empty:
        return

    grafico_datos = datos.copy()
    grafico_datos[columna_x] = (
        grafico_datos[columna_x].fillna("Sin dato").astype(str).str.strip()
        .replace("", "Sin dato")
    )
    grafico_datos[columna_y] = pd.to_numeric(
        grafico_datos[columna_y], errors="coerce"
    ).fillna(0)

    # Ordenar las categorías por cantidad total, de mayor a menor.
    if columna_color:
        orden_categorias = (
            grafico_datos.groupby(columna_x)[columna_y]
            .sum()
            .sort_values(ascending=False)
            .index.astype(str)
            .tolist()
        )
    else:
        grafico_datos = grafico_datos.sort_values(
            columna_y, ascending=False
        )
        orden_categorias = grafico_datos[columna_x].drop_duplicates().tolist()

    total_categorias = len(orden_categorias)
    total_paginas = max(1, (total_categorias + tamano_pagina - 1) // tamano_pagina)

    # Cada combinación de filtros conserva su propia página; al cambiar filtros
    # el gráfico comienza nuevamente desde la primera página.
    contexto_hash = hashlib.md5(str(contexto).encode("utf-8")).hexdigest()[:10]
    clave_pagina = f"pagina_materiales_{clave}_{contexto_hash}"
    pagina = int(st.session_state.get(clave_pagina, 0))
    pagina = min(max(pagina, 0), total_paginas - 1)
    st.session_state[clave_pagina] = pagina

    inicio = pagina * tamano_pagina
    categorias_pagina = orden_categorias[inicio:inicio + tamano_pagina]
    datos_pagina = grafico_datos[
        grafico_datos[columna_x].isin(categorias_pagina)
    ].copy()

    argumentos = {
        "data_frame": datos_pagina,
        "x": columna_x,
        "y": columna_y,
        "text": columna_y,
        "title": titulo,
        "labels": etiquetas or {
            columna_x: titulo_eje_x,
            columna_y: titulo_eje_y,
        },
        "category_orders": {columna_x: categorias_pagina},
    }
    if columna_color:
        argumentos["color"] = columna_color
        argumentos["barmode"] = "group"
        if colores:
            argumentos["color_discrete_map"] = colores

    figura = px.bar(**argumentos)
    figura.update_traces(
        texttemplate="%{text:,.2f}",
        textposition="outside",
        cliponaxis=False,
    )
    figura.update_layout(
        xaxis_title=titulo_eje_x,
        yaxis_title=titulo_eje_y,
        height=480,
        margin=dict(l=60, r=35, t=70, b=145),
        uniformtext_minsize=9,
        uniformtext_mode="hide",
    )
    if columna_color and titulo_leyenda:
        figura.update_layout(legend_title=titulo_leyenda)
    figura.update_xaxes(tickangle=-35, automargin=True)
    figura.update_yaxes(automargin=True)
    st.plotly_chart(figura, use_container_width=True)

    fin = min(inicio + tamano_pagina, total_categorias)
    if total_paginas > 1:
        anterior, indicador, siguiente = st.columns([1, 2, 1])
        with anterior:
            if st.button(
                "◀ Anterior",
                key=f"{clave_pagina}_anterior",
                disabled=pagina == 0,
                use_container_width=True,
            ):
                st.session_state[clave_pagina] = pagina - 1
                st.rerun()
        with indicador:
            st.markdown(
                f"<div style='text-align:center; padding-top:7px;'>"
                f"Mostrando <b>{inicio + 1}–{fin}</b> de <b>{total_categorias}</b> "
                f"· Página <b>{pagina + 1}</b> de <b>{total_paginas}</b>"
                f"</div>",
                unsafe_allow_html=True,
            )
        with siguiente:
            if st.button(
                "Siguiente ▶",
                key=f"{clave_pagina}_siguiente",
                disabled=pagina >= total_paginas - 1,
                use_container_width=True,
            ):
                st.session_state[clave_pagina] = pagina + 1
                st.rerun()
    else:
        st.caption(f"Mostrando {total_categorias} de {total_categorias} categorías.")


def render_materiales():
    """Interfaz independiente para consultar y reportar los materiales."""
    st.title("📦 REPORTE DE MATERIALES")
    st.caption("Fuente: Google Sheets · Pestaña MATERIALES")

    col_refrescar, col_info = st.columns([1, 3])
    with col_refrescar:
        if st.button("🔄 Actualizar materiales", use_container_width=True):
            cargar_materiales.clear()
            st.rerun()
    with col_info:
        st.caption("La información se almacena en caché durante 30 minutos.")

    try:
        dfm = cargar_materiales()
    except Exception as error:
        st.error(f"No se pudieron cargar los materiales: {error}")
        return

    if dfm.empty:
        st.warning("La hoja MATERIALES no contiene registros.")
        return

    # Los filtros se construyen en cascada: Unidad -> Periodo -> Zona -> Cuadrilla.
    st.sidebar.subheader("📦 Filtros de materiales")

    VALOR_SELECCIONE = "Seleccione..."
    VALOR_TODAS = "Todas"

    def reiniciar_filtros_materiales_desde_unidad():
        st.session_state["material_periodo"] = VALOR_SELECCIONE
        st.session_state["material_zona"] = VALOR_SELECCIONE
        st.session_state["material_cuadrilla"] = VALOR_SELECCIONE

    def reiniciar_filtros_materiales_desde_periodo():
        st.session_state["material_zona"] = VALOR_TODAS
        st.session_state["material_cuadrilla"] = VALOR_TODAS

    def reiniciar_filtro_materiales_desde_zona():
        st.session_state["material_cuadrilla"] = VALOR_TODAS

    # 1. Unidad de negocio: selección única y sin opción "TODOS".
    unidades = sorted(
        x for x in dfm["unidad_negocio"].dropna().astype(str).str.strip().unique()
        if x
    )
    opciones_unidad = [VALOR_SELECCIONE] + unidades
    if st.session_state.get("material_unidad") not in opciones_unidad:
        st.session_state["material_unidad"] = VALOR_SELECCIONE

    unidad = st.sidebar.selectbox(
        "🏢 Unidad de negocio",
        options=opciones_unidad,
        key="material_unidad",
        on_change=reiniciar_filtros_materiales_desde_unidad,
    )

    # Los periodos se obtienen únicamente de los registros de la unidad elegida.
    df_unidad = (
        dfm[dfm["unidad_negocio"] == unidad].copy()
        if unidad != VALOR_SELECCIONE
        else dfm.iloc[0:0].copy()
    )
    periodos = sorted(
        (
            x for x in df_unidad["periodo"].dropna().astype(str).str.strip().unique()
            if x
        ),
        key=lambda valor: (
            (0, int(valor)) if re.fullmatch(r"\d{6}", valor)
            else (1, valor.casefold())
        ),
    )
    opciones_periodo = [VALOR_SELECCIONE] + periodos
    if st.session_state.get("material_periodo") not in opciones_periodo:
        st.session_state["material_periodo"] = VALOR_SELECCIONE

    periodo = st.sidebar.selectbox(
        "📅 Periodo",
        options=opciones_periodo,
        format_func=lambda valor: (
            VALOR_SELECCIONE if valor == VALOR_SELECCIONE
            else formatear_periodo(valor)
        ),
        key="material_periodo",
        disabled=unidad == VALOR_SELECCIONE,
        on_change=reiniciar_filtros_materiales_desde_periodo,
    )

    # 3. Zona: solo las zonas presentes en la unidad y periodo seleccionados.
    df_periodo = (
        df_unidad[df_unidad["periodo"] == periodo].copy()
        if periodo != VALOR_SELECCIONE
        else df_unidad.iloc[0:0].copy()
    )
    zonas = sorted(
        x for x in df_periodo["zona"].dropna().astype(str).str.strip().unique()
        if x
    )
    opciones_zona = (
        [VALOR_TODAS] + zonas
        if periodo != VALOR_SELECCIONE
        else [VALOR_SELECCIONE]
    )
    if st.session_state.get("material_zona") not in opciones_zona:
        st.session_state["material_zona"] = (
            VALOR_TODAS if periodo != VALOR_SELECCIONE else VALOR_SELECCIONE
        )

    zona = st.sidebar.selectbox(
        "🗺️ Zona",
        options=opciones_zona,
        key="material_zona",
        disabled=periodo == VALOR_SELECCIONE,
        on_change=reiniciar_filtro_materiales_desde_zona,
    )

    # 4. Cuadrilla: solo las cuadrillas de la zona elegida.
    df_zona = (
        df_periodo[df_periodo["zona"] == zona].copy()
        if periodo != VALOR_SELECCIONE and zona != VALOR_TODAS
        else df_periodo.copy()
    )
    cuadrillas = sorted(
        x for x in df_zona["cuadrilla"].dropna().astype(str).str.strip().unique()
        if x
    )
    opciones_cuadrilla = (
        [VALOR_TODAS] + cuadrillas
        if periodo != VALOR_SELECCIONE
        else [VALOR_SELECCIONE]
    )
    if st.session_state.get("material_cuadrilla") not in opciones_cuadrilla:
        st.session_state["material_cuadrilla"] = (
            VALOR_TODAS if periodo != VALOR_SELECCIONE else VALOR_SELECCIONE
        )

    cuadrilla = st.sidebar.selectbox(
        "👷 Cuadrilla",
        options=opciones_cuadrilla,
        key="material_cuadrilla",
        disabled=periodo == VALOR_SELECCIONE,
    )

    # Aplicar la cadena de filtros antes de ofrecer las fechas disponibles.
    filtrado = df_zona.copy()
    if cuadrilla != VALOR_TODAS and cuadrilla != VALOR_SELECCIONE:
        filtrado = filtrado[filtrado["cuadrilla"] == cuadrilla]

    fechas = sorted(
        filtrado["fecha"].dropna().dt.strftime("%Y-%m-%d").unique().tolist()
    )
    opciones_fecha = ["TODAS"] + fechas
    if st.session_state.get("material_fecha") not in opciones_fecha:
        st.session_state["material_fecha"] = "TODAS"

    fecha = st.sidebar.selectbox(
        "📆 Fecha",
        opciones_fecha,
        key="material_fecha",
        disabled=unidad == VALOR_SELECCIONE or periodo == VALOR_SELECCIONE,
    )

    if unidad == VALOR_SELECCIONE:
        st.info("Seleccione una unidad de negocio para visualizar los materiales.")
        return
    if periodo == VALOR_SELECCIONE:
        st.info("Seleccione un periodo para visualizar los materiales.")
        return
    if fecha != "TODAS":
        filtrado = filtrado[
            filtrado["fecha"].dt.strftime("%Y-%m-%d") == fecha
        ]

    if filtrado.empty:
        st.info("No hay materiales para los filtros seleccionados.")
        return

    resumen_electro = resumen_por_material(
        filtrado, "material electrocentro", "cantidad"
    )
    resumen_menudos = resumen_por_material(
        filtrado, "material menudos global micha", "cantidad menudos"
    )

    st.divider()
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Registros", f"{len(filtrado):,}")
    k2.metric("Materiales Electrocentro", f"{filtrado['material electrocentro'].ne('').sum():,}")
    k3.metric("Materiales Menudos", f"{filtrado['material menudos global micha'].ne('').sum():,}")
    k4.metric("Suministros", f"{filtrado.loc[filtrado['suministro'].ne(''), 'suministro'].nunique():,}")

    # La paginación se separa por combinación de filtros para que cada
    # gráfico vuelva a la primera página cuando cambia la consulta.
    contexto_paginacion = "|".join(
        str(valor) for valor in (unidad, periodo, zona, cuadrilla, fecha)
    )

    st.subheader("📊 Consumo de materiales de Electrocentro")
    if resumen_electro.empty:
        st.info("No hay materiales de Electrocentro en los filtros seleccionados.")
    else:
        pesta_grafico, pesta_tabla = st.tabs(["📊 Gráfico", "📋 Tabla"])
        with pesta_grafico:
            mostrar_grafico_materiales_paginado(
                datos=resumen_electro,
                columna_x="material",
                columna_y="cantidad_total",
                titulo="Cantidad utilizada por material",
                clave="electrocentro",
                titulo_eje_x="Material",
                contexto=contexto_paginacion,
            )
        with pesta_tabla:
            st.dataframe(resumen_electro, use_container_width=True, hide_index=True)

    st.subheader("🧰 Consumo de materiales de Menudos Global Micha")
    if resumen_menudos.empty:
        st.info("No hay materiales de Menudos Global Micha en los filtros seleccionados.")
    else:
        pesta_grafico_m, pesta_tabla_m = st.tabs(["📊 Gráfico", "📋 Tabla"])
        with pesta_grafico_m:
            mostrar_grafico_materiales_paginado(
                datos=resumen_menudos,
                columna_x="material",
                columna_y="cantidad_total",
                titulo="Cantidad de menudos utilizada por material",
                clave="menudos",
                titulo_eje_x="Material",
                contexto=contexto_paginacion,
            )
        with pesta_tabla_m:
            st.dataframe(resumen_menudos, use_container_width=True, hide_index=True)

    # ============================================================
    # COMPARATIVOS DE CANTIDAD POR ZONA Y POR CUADRILLA
    # Cada gráfico identifica el origen del material.
    # ============================================================
    def resumen_cantidad_por_dimension(datos, columna_dimension):
        partes = []
        fuentes = [
            ("material electrocentro", "cantidad", "Electrocentro"),
            (
                "material menudos global micha",
                "cantidad menudos",
                "Menudos Global Micha",
            ),
        ]

        for columna_material, columna_cantidad, tipo_material in fuentes:
            parte = datos[
                datos[columna_material].astype(str).str.strip().ne("")
            ][[columna_dimension, columna_material, columna_cantidad]].copy()

            if parte.empty:
                continue

            parte[columna_dimension] = (
                parte[columna_dimension]
                .fillna("")
                .astype(str)
                .str.strip()
                .replace("", "Sin dato")
            )
            parte[columna_cantidad] = pd.to_numeric(
                parte[columna_cantidad], errors="coerce"
            ).fillna(0)

            agrupado = (
                parte.groupby(columna_dimension, as_index=False)[columna_cantidad]
                .sum()
                .rename(
                    columns={
                        columna_dimension: "dimension",
                        columna_cantidad: "cantidad",
                    }
                )
            )
            agrupado["tipo_material"] = tipo_material
            partes.append(agrupado)

        if not partes:
            return pd.DataFrame(columns=["dimension", "cantidad", "tipo_material"])

        return pd.concat(partes, ignore_index=True)

    colores_origen = {
        "Electrocentro": "#3498db",
        "Menudos Global Micha": "#f39c12",
    }
    etiquetas_comparativo = {
        "dimension": "Categoría",
        "cantidad": "Cantidad",
        "tipo_material": "Origen del material",
    }

    resumen_zona = resumen_cantidad_por_dimension(filtrado, "zona")
    st.divider()
    st.subheader("📊 Cantidad por Zona")
    if resumen_zona.empty:
        st.info("No hay cantidades de materiales por zona en los filtros seleccionados.")
    else:
        mostrar_grafico_materiales_paginado(
            datos=resumen_zona,
            columna_x="dimension",
            columna_y="cantidad",
            titulo="Cantidad por zona: Electrocentro vs. Menudos Global Micha",
            clave="zona",
            titulo_eje_x="Zona",
            columna_color="tipo_material",
            titulo_leyenda="Origen del material",
            colores=colores_origen,
            etiquetas=etiquetas_comparativo,
            contexto=contexto_paginacion,
        )

    resumen_cuadrilla = resumen_cantidad_por_dimension(filtrado, "cuadrilla")
    st.subheader("👷 Cantidad por Cuadrilla")
    if resumen_cuadrilla.empty:
        st.info("No hay cantidades de materiales por cuadrilla en los filtros seleccionados.")
    else:
        mostrar_grafico_materiales_paginado(
            datos=resumen_cuadrilla,
            columna_x="dimension",
            columna_y="cantidad",
            titulo="Cantidad por cuadrilla: Electrocentro vs. Menudos Global Micha",
            clave="cuadrilla",
            titulo_eje_x="Cuadrilla",
            columna_color="tipo_material",
            titulo_leyenda="Origen del material",
            colores=colores_origen,
            etiquetas=etiquetas_comparativo,
            contexto=contexto_paginacion,
        )

    st.divider()
    st.subheader("📋 Detalle de materiales")
    detalle = filtrado[COLUMNAS_MATERIALES].copy()
    st.dataframe(detalle, use_container_width=True, hide_index=True)
    descargar_reporte_materiales(detalle, resumen_electro, resumen_menudos)


def formatear_periodo(valor):
    texto = str(valor).strip()

    if re.fullmatch(r"\d{6}", texto):
        try:
            anio = int(texto[:4])
            mes = int(texto[4:6])
            return f"{calendar.month_name[mes].capitalize()} {anio}"
        except (ValueError, IndexError):
            return texto

    return texto


def etiqueta_filtro(valor):
    return valor or "Sin dato"


def etiqueta_costo(valor):
    if pd.isna(valor):
        return ""
    return f"S/ {float(valor):,.2f}"


def descargar_excel(df, nombre):
    salida = io.BytesIO()

    with pd.ExcelWriter(salida, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Reporte")

    st.download_button(
        label="📥 Descargar reporte (Excel)",
        data=salida.getvalue(),
        file_name=nombre,
        mime=(
            "application/vnd.openxmlformats-officedocument."
            "spreadsheetml.sheet"
        ),
        use_container_width=True,
    )


def estilo_barra_con_costo(valores):
    valores = pd.to_numeric(
        pd.Series(valores), errors="coerce"
    ).fillna(0)

    maximo = valores.max() if not valores.empty else 0

    posiciones = [
        "inside" if maximo > 0 and valor >= maximo * 0.12
        else "outside"
        for valor in valores
    ]

    return dict(
        textposition=posiciones,
        textfont=ESTILO_ETIQUETA_COSTO,
        insidetextanchor="middle",
        cliponaxis=False,
    )

def fijar_visibilidad_texto(fig):
    """
    Ajusta el eje Y para dejar espacio a las etiquetas
    de los costos sin modificar las dimensiones del gráfico.
    """

    maximos = []

    for trace in fig.data:
        if trace.y is not None:
            valores = pd.to_numeric(
                pd.Series(trace.y),
                errors="coerce",
            ).dropna()

            if not valores.empty:
                maximos.extend(valores.tolist())

    maximo = max(maximos) if maximos else 0

    limite_superior = (
        maximo * 1.30 if maximo > 0 else 1
    )

    fig.update_yaxes(
        range=[0, limite_superior],
        automargin=True,
        fixedrange=False,
    )

    return fig

# ============================================================
# CONFIGURACIÓN VISUAL DE LOS GRÁFICOS
# ============================================================

ALTO_GRAFICO = 450

def mostrar_grafico(fig):
    """
    Evita que la selección de columnas altere
    la apariencia de los gráficos.
    """

    fig.update_layout(
        height=450,
        autosize=True,
        dragmode=False,
        clickmode="none",
        uirevision="grafico_estable",
        margin=dict(
            l=60,
            r=40,
            t=65,
            b=100,
        ),
        font=dict(
            family="Arial, sans-serif",
            size=12,
        ),
    )

    fig.update_xaxes(
        automargin=True,
        fixedrange=True,
    )

    fig.update_yaxes(
        automargin=True,
        fixedrange=True,
    )

    st.plotly_chart(
        fig,
        use_container_width=True,
        theme="streamlit",
        config={
            "responsive": True,
            "displaylogo": False,
            "scrollZoom": False,
            "modeBarButtonsToRemove": [
                "select2d",
                "lasso2d",
                "toggleSpikelines",
                "hoverClosestCartesian",
                "hoverCompareCartesian",
            ],
        },
    )
def render():
    st.sidebar.title("📊 Módulos")
    modulo_seleccionado = st.sidebar.radio(
        "Selecciona el reporte",
        ["📈 Producción", "📦 Materiales"],
        key="modulo_reporte_activo",
    )
    st.sidebar.divider()

    if st.sidebar.button("🔄 Refrescar datos", key="refrescar_produccion", use_container_width=True):
        cargar_datos.clear()
        cargar_materiales.clear()
        st.rerun()

    st.sidebar.caption("La lectura se actualiza cada 30 minutos o al refrescar.")

    # Se ejecuta un solo módulo a la vez para mostrar exclusivamente
    # sus filtros en el panel lateral.
    if modulo_seleccionado == "📦 Materiales":
        render_materiales()
        return

    st.sidebar.subheader("🔎 Filtros de producción")
    try:
        df = cargar_datos()
    except Exception as e:
        mensaje = str(e)
        if es_error_cuota_google(e) or "limitando temporalmente" in mensaje.lower():
            st.warning(
                "Los datos de Google Sheets no están disponibles temporalmente "
                "por límite de solicitudes. El dashboard reutilizará la última "
                "lectura correcta cuando exista. Espera unos minutos antes de "
                "volver a actualizar."
            )
        else:
            st.error(f"No se pudo cargar el reporte de producción: {mensaje}")
        df = None

    if df is None:
        pass
    elif df.empty:
        st.warning("No hay registros en el consolidado todavía.")
    else:
        # La fecha original se conserva para los filtros.
        df["_fecha_dt"] = pd.to_datetime(
            df["fecha"],
            format="mixed",
            dayfirst=True,
            errors="coerce",
        )


        # ============================================================
        # BARRA LATERAL: FILTROS
        # ============================================================

        # ------------------------------------------------------------
        # FILTRO POR UNIDAD DE NEGOCIO
        # ------------------------------------------------------------

        unidades_disponibles = sorted(
            df["unidad_negocio"]
            .dropna()
            .astype(str)
            .str.strip()
            .unique()
            .tolist()
        )

        unidad_seleccionada = st.sidebar.selectbox(
            "🏢 UnidadNegocio",
            options=["Seleccione"] + unidades_disponibles,
            index=0,
            key="filtro_unidad_negocio",
        )

        # No mostrar reportes hasta que se seleccione una sola unidad.
        if unidad_seleccionada == "Seleccione":
            st.info("Seleccione una unidad de negocio para visualizar la producción.")
            st.stop()

        # Filtrar los datos únicamente por la unidad seleccionada.
        df = df[
            df["unidad_negocio"].astype(str).str.strip() == unidad_seleccionada
        ].copy()

        # ------------------------------------------------------------
        # 1. FILTRO POR PERIODO
        # ------------------------------------------------------------

        periodos_disponibles = (
            df["periodo"]
            .astype(str)
            .str.strip()
            .replace("", pd.NA)
            .dropna()
            .unique()
        )

        periodos_ordenados = sorted(
            periodos_disponibles,
            key=lambda p: (formatear_periodo(p), p),
        )

        opciones_periodo = ["Seleccione"] + periodos_ordenados

        periodo_filtro = st.sidebar.selectbox(
            "📅 Periodo (Año y mes)",
            options=opciones_periodo,
            index=0,
            format_func=lambda valor: (
                "Seleccione" if valor == "Seleccione"
                else formatear_periodo(valor)
            ),
            key="filtro_periodo",
        )

        # No mostrar reportes hasta que se seleccione un único periodo.
        if periodo_filtro == "Seleccione":
            st.info("Seleccione un periodo para visualizar la producción.")
            st.stop()

        # ------------------------------------------------------------
        # 2. FILTRO POR FECHA: VALORES ÚNICOS SEGÚN EL PERIODO
        # ------------------------------------------------------------

        df_periodo = df[
            df["periodo"].astype(str).str.strip()
            == str(periodo_filtro).strip()
        ].copy()

        fechas_disponibles = (
            df_periodo["fecha"]
            .dropna()
            .astype(str)
            .str.strip()
        )

        fechas_disponibles = fechas_disponibles[
            fechas_disponibles != ""
        ].drop_duplicates().tolist()

        opciones_fecha = ["TODOS"] + sorted(fechas_disponibles)

        fecha_opcion = st.sidebar.selectbox(
            "📆 Fecha",
            options=opciones_fecha,
            index=0,
        )

        fecha_filtro = None if fecha_opcion == "TODOS" else fecha_opcion

        # ------------------------------------------------------------
        # 3. FILTROS ADICIONALES
        # ------------------------------------------------------------

        procesos_disponibles = sorted(
            df_periodo["proceso"]
            .dropna()
            .astype(str)
            .str.strip()
            .unique()
        )

        procesos_filtro = st.sidebar.multiselect(
            "⚙️ Proceso",
            options=procesos_disponibles,
            default=procesos_disponibles,
            format_func=etiqueta_filtro,
        )

        zonas_disponibles = sorted(
            df_periodo["zona"]
            .dropna()
            .astype(str)
            .str.strip()
            .unique()
        )

        zonas_filtro = st.sidebar.multiselect(
            "🗺️ Zona",
            options=zonas_disponibles,
            default=zonas_disponibles,
            format_func=etiqueta_filtro,
        )

        cuadrillas_disponibles = sorted(
            df_periodo["cuadrilla"]
            .dropna()
            .astype(str)
            .str.strip()
            .unique()
        )

        cuadrillas_filtro = st.sidebar.multiselect(
            "👷 Cuadrilla / Técnico",
            options=cuadrillas_disponibles,
            default=cuadrillas_disponibles,
            format_func=etiqueta_filtro,
        )

        # ------------------------------------------------------------
        # APLICAR FILTROS
        # ------------------------------------------------------------

        df_filtrado = df_periodo.copy()

        if fecha_filtro is not None:
            df_filtrado = df_filtrado[
                df_filtrado["fecha"].astype(str).str.strip()
                == fecha_filtro
            ]

        df_filtrado = df_filtrado[
            df_filtrado["proceso"].astype(str).str.strip().isin(procesos_filtro)
            & df_filtrado["zona"].astype(str).str.strip().isin(zonas_filtro)
            & df_filtrado["cuadrilla"].astype(str).str.strip().isin(cuadrillas_filtro)
        ]

        if df_filtrado.empty:
            st.info("Seleccione una o mas unidades de negocio")
            st.stop()


        # ============================================================
        # ENCABEZADO E INDICADORES
        # ============================================================

        titulo_periodo = formatear_periodo(periodo_filtro)

        titulo_fecha = (
            " - " + str(fecha_filtro)
            if fecha_filtro is not None
            else ""
        )

        st.title("📈 REPORTES DE PRODUCCIÓN")

        titulo_unidad = unidad_seleccionada

        st.caption(
            f"🏢 {titulo_unidad} | "
            f"📅 {titulo_periodo}{titulo_fecha}"
        )

        # ============================================================
        # FILA INDEPENDIENTE: META MENSUAL Y AVANCE ESPERADO
        # ============================================================

        clave_unidad = normalizar_texto(unidad_seleccionada)
        meta_mensual = METAS_MENSUALES.get(clave_unidad)

        fecha_actual = datetime.now()

        # Determinar el año y mes seleccionados. Se priorizan las fechas reales
        # asociadas al periodo y, si no existen, se interpreta el código YYYYMM.
        fechas_periodo_validas = df_periodo["_fecha_dt"].dropna()
        if not fechas_periodo_validas.empty:
            periodos_calendario = fechas_periodo_validas.dt.to_period("M").unique()
        else:
            periodos_calendario = []

        if len(periodos_calendario) == 1:
            anio_periodo = int(periodos_calendario[0].year)
            mes_periodo = int(periodos_calendario[0].month)
        elif re.fullmatch(r"\d{6}", str(periodo_filtro).strip()):
            anio_periodo = int(str(periodo_filtro).strip()[:4])
            mes_periodo = int(str(periodo_filtro).strip()[4:6])
        else:
            # Último recurso: extraer año y mes de un periodo expresado como texto.
            fecha_periodo = pd.to_datetime(
                str(periodo_filtro), errors="coerce", dayfirst=True
            )
            if pd.isna(fecha_periodo):
                st.error(
                    f"No se pudo identificar el mes y año del periodo "
                    f"seleccionado: {periodo_filtro}."
                )
                st.stop()
            anio_periodo = int(fecha_periodo.year)
            mes_periodo = int(fecha_periodo.month)

        dias_mes = calendar.monthrange(anio_periodo, mes_periodo)[1]
        periodo_seleccionado = (anio_periodo, mes_periodo)
        periodo_actual = (fecha_actual.year, fecha_actual.month)

        if periodo_seleccionado < periodo_actual:
            # Mes ya concluido: considerar todos sus días calendario.
            dia_transcurrido = dias_mes
            texto_corte_periodo = "al cierre del mes"
        elif periodo_seleccionado == periodo_actual:
            # Mes en curso: considerar únicamente el día actual.
            dia_transcurrido = fecha_actual.day
            texto_corte_periodo = f"al día {dia_transcurrido}"
        else:
            # Periodo futuro: todavía no hay días transcurridos.
            dia_transcurrido = 0
            texto_corte_periodo = "antes del inicio del mes"

        if meta_mensual is None:
            st.warning(
                f"No se ha configurado una meta mensual fija para "
                f"{unidad_seleccionada}."
            )
            monto_esperado = 0.0
            porcentaje_esperado = 0.0
            porcentaje_avance = 0.0
        else:
            monto_esperado = (
                (meta_mensual / dias_mes) * dia_transcurrido
                if dias_mes > 0 else 0.0
            )

            # Porcentaje esperado: monto esperado acumulado / meta mensual.
            porcentaje_esperado = (
                (monto_esperado / meta_mensual) * 100
                if meta_mensual > 0 else 0.0
            )

            # Avance real: costo total del conjunto de datos filtrado / meta mensual.
            costo_total_filtrado = df_filtrado["costo_total"].sum(skipna=True)
            porcentaje_avance = (
                (costo_total_filtrado / meta_mensual) * 100
                if meta_mensual > 0 else 0.0
            )

        meta_col, monto_dia_col, porcentaje_esperado_col, porcentaje_avance_col = st.columns(4)
        meta_col.metric(
            "Meta mensual",
            f"S/ {meta_mensual:,.2f}" if meta_mensual is not None else "No configurada",
        )
        monto_dia_col.metric(
            f"Monto esperado {texto_corte_periodo}",
            f"S/ {monto_esperado:,.2f}",
            help=(
                "Meta mensual dividida entre los días calendario del mes "
                "y multiplicada por el día transcurrido."
            ),
        )
        porcentaje_esperado_col.metric(
            "% esperado de la meta",
            f"{porcentaje_esperado:,.2f}%",
            help="Monto esperado acumulado al día actual dividido entre la meta mensual.",
        )
        porcentaje_avance_col.metric(
            "% de Avance",
            f"{porcentaje_avance:,.2f}%",
            help="Costo total de los registros filtrados dividido entre la meta mensual.",
        )

        st.divider()

        c1, c2, c3, c4 = st.columns(4)

        c1.metric("Registros", f"{len(df_filtrado):,}")

        c2.metric(
            "Cantidad total producida",
            f"{df_filtrado['cantidad'].sum(skipna=True):,.0f}",
        )

        c3.metric(
            "Costo total",
            f"S/ {df_filtrado['costo_total'].sum(skipna=True):,.2f}",
        )

        cuadrillas_activas = df_filtrado["cuadrilla"].nunique()
        c4.metric("Cuadrillas activas", f"{cuadrillas_activas:,}")


        # ============================================================
        # TODOS LOS REPORTES SE MUESTRAN EN LA MISMA PÁGINA
        # (El selector "Reporte que desea visualizar" fue eliminado)
        # ============================================================

        # REPORTE: MONTO POR CUADRILLA
        # Se retiró el reporte duplicado de producción por cuadrilla.
        # ============================================================


        # ============================================================

        st.divider()
        st.subheader("📊 Monto por cuadrilla")

        monto_cuadrilla = (
            df_filtrado.groupby("cuadrilla")
            .agg(
                monto=("costo_total", "sum"),
                registros=("cantidad", "size"),
                cantidad=("cantidad", "sum"),
                dias_trabajados=(
                    "_fecha_dt",
                    lambda x: x.dropna().dt.normalize().nunique(),
                ),
            )
            .reset_index()
            .sort_values("monto", ascending=False)
        )

        monto_cuadrilla = monto_cuadrilla[
            ["cuadrilla", "monto", "registros", "cantidad", "dias_trabajados"]
        ]

        pesta_grafico, pesta_tabla = st.tabs(["📊 Gráfico", "📋 Tabla"])

        with pesta_grafico:
            fig_monto = px.bar(
                monto_cuadrilla,
                x="cuadrilla",
                y="monto",
                color_discrete_sequence=["#d62728"],
                text=monto_cuadrilla["monto"].apply(etiqueta_costo),
                custom_data=["monto", "cantidad", "registros"],
                title="Monto (S/) por cuadrilla",
            )

            fig_monto.update_traces(
                hovertemplate=(
                    "Cuadrilla: %{x}<br>"
                    "Monto: S/ %{customdata[0]:,.2f}<br>"
                    "Cantidad producida: %{customdata[1]:,.0f}<br>"
                    "Registros: %{customdata[2]}"
                    "<extra></extra>"
                ),
                **estilo_barra_con_costo(monto_cuadrilla["monto"]),
            )

            fig_monto.update_layout(
                xaxis_title="Cuadrilla / Técnico",
                yaxis=dict(title="Monto (S/)"),
                showlegend=False,
            )

            fijar_visibilidad_texto(fig_monto)
            mostrar_grafico(fig_monto)

        with pesta_tabla:
            monto_cuadrilla_mostrar = monto_cuadrilla.copy()
            monto_cuadrilla_mostrar["monto"] = (
                monto_cuadrilla_mostrar["monto"].round(2)
            )

            st.dataframe(
                monto_cuadrilla_mostrar,
                use_container_width=True,
                hide_index=True,
            )

            descargar_excel(
                monto_cuadrilla_mostrar,
                f"monto_por_cuadrilla_{datetime.now().strftime('%Y%m%d')}.xlsx",
            )


        # ============================================================
        # REPORTE 4: PRODUCCIÓN POR ZONA
        # ============================================================

        st.divider()
        st.subheader("📊 Producción por zona")

        por_zona = (
            df_filtrado.groupby("zona")
            .agg(
                registros=("cantidad", "size"),
                cantidad=("cantidad", "sum"),
                costo_total=("costo_total", "sum"),
            )
            .reset_index()
            .sort_values("cantidad", ascending=False)
        )

        c1, c2 = st.columns([2, 1])

        with c1:
            fig_zona = px.bar(
                por_zona,
                x="zona",
                y="cantidad",
                color="zona",
                color_discrete_map={
                    "UB": "#1f77b4",
                    "UR": "#ff7f0e",
                    "R": "#2ca02c",
                },
                text=por_zona["costo_total"].apply(etiqueta_costo),
                custom_data=["costo_total", "registros"],
                title="Producción por zona (etiqueta = costo total S/)",
            )

            fig_zona.update_traces(
                hovertemplate=(
                    "Zona: %{x}<br>"
                    "Cantidad: %{y:,.0f}<br>"
                    "Costo total: S/ %{customdata[0]:,.2f}<br>"
                    "Registros: %{customdata[1]}"
                    "<extra></extra>"
                ),
                **estilo_barra_con_costo(por_zona["cantidad"]),
            )

            fig_zona.update_layout(
                showlegend=False,
                xaxis_title="Zona",
                yaxis_title="Cantidad",
    
                margin=dict(l=10, r=10, t=50, b=10),
            )

            fijar_visibilidad_texto(fig_zona)
            mostrar_grafico(fig_zona)

        with c2:
            por_zona_mostrar = por_zona.copy()
            por_zona_mostrar["costo_total"] = (
                por_zona_mostrar["costo_total"].round(2)
            )

            st.dataframe(
                por_zona_mostrar,
                use_container_width=True,
                hide_index=True,
            )

            descargar_excel(
                por_zona_mostrar,
                f"produccion_por_zona_{datetime.now().strftime('%Y%m%d')}.xlsx",
            )


        # ============================================================
        # REPORTE 5: PRODUCCIÓN POR PROCESO
        # ============================================================

        st.divider()
        st.subheader("📊 Producción por proceso")

        por_proceso = (
            df_filtrado.groupby("proceso")
            .agg(
                registros=("cantidad", "size"),
                cantidad=("cantidad", "sum"),
                costo_total=("costo_total", "sum"),
                cuadrillas=("cuadrilla", "nunique"),
            )
            .reset_index()
            .sort_values("cantidad", ascending=False)
        )

        pesta_grafico, pesta_tabla = st.tabs(["📊 Gráfico", "📋 Tabla"])

        with pesta_grafico:
            fig_proceso = px.bar(
                por_proceso,
                x="proceso",
                y="cantidad",
                color="proceso",
                text=por_proceso["costo_total"].apply(etiqueta_costo),
                custom_data=["costo_total", "registros", "cuadrillas"],
                title="Cantidad producida por proceso (etiqueta = costo total S/)",
            )

            fig_proceso.update_traces(
                hovertemplate=(
                    "Proceso: %{x}<br>"
                    "Cantidad: %{y:,.0f}<br>"
                    "Costo total: S/ %{customdata[0]:,.2f}<br>"
                    "Registros: %{customdata[1]}<br>"
                    "Cuadrillas: %{customdata[2]}"
                    "<extra></extra>"
                ),
                # Los montos deben mostrarse completos también en barras pequeñas.
                textposition="outside",
                textfont=dict(size=13),
                cliponaxis=False,
            )

            fig_proceso.update_layout(
                showlegend=False,
                xaxis_title="Proceso",
                yaxis_title="Cantidad",
    
                margin=dict(l=10, r=10, t=50, b=10),
            )

            fijar_visibilidad_texto(fig_proceso)
            fig_proceso.update_layout(uniformtext_mode="show", uniformtext_minsize=12)
            mostrar_grafico(fig_proceso)

        with pesta_tabla:
            por_proceso_mostrar = por_proceso.copy()
            por_proceso_mostrar["costo_total"] = (
                por_proceso_mostrar["costo_total"].round(2)
            )

            st.dataframe(
                por_proceso_mostrar,
                use_container_width=True,
                hide_index=True,
            )

            descargar_excel(
                por_proceso_mostrar,
                f"produccion_por_proceso_{datetime.now().strftime('%Y%m%d')}.xlsx",
            )


        # ============================================================
        # REPORTE 6: TODOS LOS CÓDIGOS DE ACTIVIDAD
        # ============================================================

        st.divider()
        st.subheader("📊 Códigos y actividades")

        top_codigos = (
            df_filtrado.groupby(["codigo", "actividad"])
            .agg(
                cantidad=("cantidad", "sum"),
                costo_total=("costo_total", "sum"),
            )
            .reset_index()
            .sort_values("cantidad", ascending=False)
        )

        pesta_grafico, pesta_tabla = st.tabs(["📊 Gráfico", "📋 Tabla"])

        with pesta_grafico:
            # La navegación de este fragmento no reejecuta el dashboard completo.
            @st.fragment
            def render_codigos_paginados():
                # Navegación por grupos de cinco columnas para evitar etiquetas comprimidas.
                columnas_por_pagina = 5
                total_paginas = max(1, (len(top_codigos) + columnas_por_pagina - 1) // columnas_por_pagina)
                clave_pagina = "pagina_top_codigos_actividad"
                if clave_pagina not in st.session_state:
                    st.session_state[clave_pagina] = 0
                st.session_state[clave_pagina] = min(
                    max(0, st.session_state[clave_pagina]), total_paginas - 1
                )

                pagina_actual = st.session_state[clave_pagina]
                inicio = pagina_actual * columnas_por_pagina
                top_pagina = top_codigos.iloc[inicio:inicio + columnas_por_pagina].copy()
                # Las categorías incorporan el nombre de actividad además del código.
                # Identificador posicional: evita unir columnas con códigos repetidos.
                top_pagina["_posicion"] = [str(i) for i in range(inicio, inicio + len(top_pagina))]

                fig_top = px.bar(
                    top_pagina,
                    x="_posicion",
                    y="cantidad",
                    color_discrete_sequence=["#9467bd"],
                    text=top_pagina["costo_total"].apply(etiqueta_costo),
                    custom_data=["codigo", "actividad", "costo_total"],
                    title="Códigos y actividades (etiqueta = costo total S/)",
                )
                fig_top.update_traces(
                    hovertemplate=(
                        "Código: %{customdata[0]}<br>"
                        "Actividad: %{customdata[1]}<br>"
                        "Cantidad: %{y:,.0f}<br>"
                        "Costo total: S/ %{customdata[2]:,.2f}"
                        "<extra></extra>"
                    ),
                    textposition="outside",
                    textfont=dict(size=12),
                    cliponaxis=False,
                )
                etiquetas = [
                    str(codigo) + "<br>" + (
                        "<br>".join(
                            str(actividad or "Sin actividad")[i:i+24]
                            for i in range(0, len(str(actividad or "Sin actividad")), 24)
                        )
                    )
                    for codigo, actividad in zip(top_pagina["codigo"], top_pagina["actividad"])
                ]
                fig_top.update_xaxes(
                    title="Código y actividad",
                    tickmode="array",
                    tickvals=top_pagina["_posicion"].tolist(),
                    ticktext=etiquetas,
                    tickangle=0,
                    tickfont=dict(size=10),
                    automargin=True,
                )
                fig_top.update_layout(
                    yaxis_title="Cantidad",
                    height=570,
                    margin=dict(l=60, r=35, t=65, b=190),
                    uniformtext_mode="show",
                    uniformtext_minsize=10,
                )
                fijar_visibilidad_texto(fig_top)
                # Mantener la escala desde cero incluso después de hacer clic o arrastrar.
                # No afecta a los demás gráficos ni a la paginación.
                max_cantidad = pd.to_numeric(top_pagina["cantidad"], errors="coerce").fillna(0).max()
                max_cantidad = max(float(max_cantidad), 0.0)
                fig_top.update_yaxes(
                    range=[0, max_cantidad * 1.28 if max_cantidad > 0 else 1],
                    autorange=False,
                    fixedrange=True,
                    automargin=True,
                )
                fig_top.update_xaxes(fixedrange=True)
                fig_top.update_layout(
                    dragmode=False,
                    clickmode="none",
                    uirevision=f"codigos_pagina_{pagina_actual}",
                    selectionrevision=f"codigos_pagina_{pagina_actual}",
                )
                # Sin herramientas de zoom ni selección; conserva el tooltip al pasar el ratón.
                st.plotly_chart(
                    fig_top,
                    use_container_width=True,
                    theme="streamlit",
                    config={
                        "responsive": True,
                        "displaylogo": False,
                        "displayModeBar": False,
                        "scrollZoom": False,
                        "doubleClick": False,
                        "editable": False,
                    },
                    key="grafico_top_codigos_paginado",
                )

                anterior, indicador, siguiente = st.columns([1, 3, 1])
                with anterior:
                    if st.button("◀ Anterior", key="top_codigos_anterior",
                                 disabled=pagina_actual == 0, use_container_width=True):
                        st.session_state[clave_pagina] -= 1
                        st.rerun(scope="fragment")
                with indicador:
                    st.markdown(
                        f"<p style='text-align:center'>Mostrando {inicio + 1}–"
                        f"{inicio + len(top_pagina)} de {len(top_codigos)} "
                        f"(página {pagina_actual + 1} de {total_paginas})</p>",
                        unsafe_allow_html=True,
                    )
                with siguiente:
                    if st.button("Siguiente ▶", key="top_codigos_siguiente",
                                 disabled=pagina_actual >= total_paginas - 1,
                                 use_container_width=True):
                        st.session_state[clave_pagina] += 1
                        st.rerun(scope="fragment")

            render_codigos_paginados()

        with pesta_tabla:
            top_codigos_mostrar = top_codigos.copy()
            top_codigos_mostrar["costo_total"] = (
                top_codigos_mostrar["costo_total"].round(2)
            )

            st.dataframe(
                top_codigos_mostrar,
                use_container_width=True,
                hide_index=True,
            )

            descargar_excel(
                top_codigos_mostrar,
                f"codigos_actividades_{datetime.now().strftime('%Y%m%d')}.xlsx",
            )


        # ============================================================
        # REPORTE 7: RESUMEN CUADRILLA POR DÍA
        # ============================================================

        st.divider()
        st.subheader("📊 Resumen cuadrilla por día")

        df_pivote = df_filtrado.dropna(subset=["_fecha_dt"]).copy()

        if df_pivote.empty:
            st.warning("No hay fechas válidas para generar el resumen.")
        else:
            df_pivote["dia"] = df_pivote["_fecha_dt"].dt.strftime("%d/%m/%Y")

            pivote_cantidad = df_pivote.pivot_table(
                index="cuadrilla",
                columns="dia",
                values="cantidad",
                aggfunc="sum",
                fill_value=0,
            )

            st.dataframe(
                pivote_cantidad,
                use_container_width=True,
                height=350,
            )

            descargar_excel(
                pivote_cantidad.reset_index(),
                f"resumen_cuadrilla_dia_{datetime.now().strftime('%Y%m%d')}.xlsx",
            )


        # ============================================================
        # REPORTE 8: DETALLE COMPLETO
        # ============================================================

        st.divider()
        st.subheader("📊 Detalle de registros")

        st.dataframe(
            df_filtrado,
            use_container_width=True,
            hide_index=True,
        )

        descargar_excel(
            df_filtrado,
            f"detalle_produccion_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        )
