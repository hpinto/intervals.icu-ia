import os
import json
import datetime
import logging

# 0. CONFIGURACIÓN DE CONSOLA
logging.basicConfig(level=logging.INFO, format='%(message)s')

# 1. FORZAR INYECCIÓN DE ENTORNO LOCAL ANTES DE IMPORTAR UTILIDADES
if os.path.exists("local.settings.json"):
    with open("local.settings.json", "r") as f:
        settings = json.load(f)
        for k, v in settings.get("Values", {}).items():
            os.environ[k] = str(v)

# 2. IMPORTACIÓN DE NEGOCIO
from google import genai
from google.genai import types
from scripts.intervals_utils import AzureBlobManager

PRIORIDAD_RANK = {"A": 1, "B": 2, "C": 3}


class IntervalsWorkoutGenerator:
    def __init__(self):
        self.blob_manager = AzureBlobManager()
        self.macro_file = "config_ia/macrociclo.json"
        self.system_prompt_file = "config_ia/system_prompt.txt"
        self.manifest_file = "config_ia/manifiesto.md"
        self.csv_file = "contexto_ia.csv"
        self.lock_file = "workouts_ia/pipeline_estado.lock"

        api_key = os.environ.get("GEMINI_API_KEY")
        self.client = genai.Client(api_key=api_key) if api_key else genai.Client()
        # Variables centralizadas con fallback
        self.model_version = os.environ.get("GEMINI_MODEL_VERSION", "gemini-4-neon")
        self.thinking_level = os.environ.get("GEMINI_THINKING_LEVEL_GENERATOR", "high")

    @staticmethod
    def _default_semanas_prep(tipo):
        t = tipo.lower()
        if "marat" in t or "42k" in t or "70.3" in t or ("ironman" in t and "5150" not in t):
            return 16
        if "5150" in t or "olímpico" in t or "olimpico" in t or "21k" in t:
            return 8
        return 12

    @staticmethod
    def _default_dias_taper(prioridad):
        if prioridad == "A":
            return 14
        if prioridad == "B":
            return 5
        return 0

    def _resolver_concurrencia(self, fecha_inicio, fecha_fin, carreras):
        """
        Resuelve determinísticamente la concurrencia de carreras con ventanas traslapadas:
        - Prioridad A > B > C.
        - Prioridad C jamás secuestra la rectoría del mesociclo ni dispara taper.
        - Una carrera B cuya ventana de preparación se traslapa con una carrera A futura
          queda subordinada a la A (salvo su micro-taper específico en su semana).
        """
        carreras_validas = []
        for c in carreras:
            try:
                f_c = datetime.datetime.strptime(c["fecha"], "%Y-%m-%d").date()
            except (ValueError, KeyError):
                logging.error("[Error] Fecha inválida en calendario_carreras. Use YYYY-MM-DD.")
                continue

            c_norm = dict(c)
            prio = str(c_norm.get("prioridad", "B")).upper()
            if prio not in PRIORIDAD_RANK:
                prio = "B"
            c_norm["prioridad"] = prio
            c_norm["semanas_prep"] = int(
                c_norm.get("semanas_prep", self._default_semanas_prep(c_norm.get("tipo", "")))
            )
            c_norm["dias_taper"] = (
                0 if prio == "C" else int(c_norm.get("dias_taper", self._default_dias_taper(prio)))
            )
            c_norm["_fecha"] = f_c
            c_norm["_inicio_prep"] = f_c - datetime.timedelta(weeks=c_norm["semanas_prep"])
            carreras_validas.append(c_norm)

        carreras_validas.sort(key=lambda x: x["_fecha"])

        # 1. Recuperación post-competencia Prioridad A (0 a 14 días tras el evento)
        for c in carreras_validas:
            dias_pasados = (fecha_inicio - c["_fecha"]).days
            if 0 <= dias_pasados <= 14 and c["prioridad"] == "A":
                return "TRANSICION", c, [], [], None

        # 2. Carreras futuras (incluye eventos que caen dentro de la semana planificada)
        futuras = [c for c in carreras_validas if c["_fecha"] >= fecha_inicio]
        if not futuras:
            return None, None, [], [], None

        # 3. Candidatas a carrera rectora: excluir C salvo que solo existan carreras C
        candidatas = [c for c in futuras if c["prioridad"] in ("A", "B")]
        if not candidatas:
            candidatas = futuras

        futuras_a = [c for c in candidatas if c["prioridad"] == "A"]

        # Subordinar carreras B cuya ventana se traslapa con una carrera A futura
        no_subordinadas = []
        for c in candidatas:
            if c["prioridad"] == "B":
                traslapa_con_a = any(
                    c["_fecha"] >= a["_inicio_prep"] and c["_inicio_prep"] <= a["_fecha"]
                    for a in futuras_a
                )
                if traslapa_con_a:
                    continue
            no_subordinadas.append(c)

        if not no_subordinadas:
            no_subordinadas = candidatas

        # Priorizar las candidatas cuya ventana de preparación ya está activa esta semana
        activas = [c for c in no_subordinadas if fecha_fin >= c["_inicio_prep"]]
        if activas:
            activas.sort(key=lambda x: (PRIORIDAD_RANK[x["prioridad"]], x["_fecha"]))
            carrera_rectora = activas[0]
        else:
            no_subordinadas.sort(key=lambda x: x["_fecha"])
            carrera_rectora = no_subordinadas[0]

        secundarias_futuras = [c for c in futuras if c is not carrera_rectora]
        secundarias_semana = [
            c for c in secundarias_futuras if fecha_inicio <= c["_fecha"] <= fecha_fin
        ]

        # 4. Evaluación de Taper (A > B; Prioridad C jamás activa taper)
        if carrera_rectora["dias_taper"] > 0:
            inicio_taper_r = carrera_rectora["_fecha"] - datetime.timedelta(days=carrera_rectora["dias_taper"])
            if carrera_rectora["prioridad"] == "A" and (
                fecha_inicio >= inicio_taper_r or fecha_inicio <= carrera_rectora["_fecha"] <= fecha_fin
            ):
                return "TAPER_A", carrera_rectora, secundarias_futuras, secundarias_semana, carrera_rectora
            if carrera_rectora["prioridad"] == "B" and (
                fecha_inicio >= inicio_taper_r or fecha_inicio <= carrera_rectora["_fecha"] <= fecha_fin
            ):
                return "TAPER_B", carrera_rectora, secundarias_futuras, secundarias_semana, carrera_rectora

        # 5. Micro-taper para carrera secundaria Prioridad B cuya semana/taper cae ahora
        for c_sec in secundarias_futuras:
            if c_sec["prioridad"] == "B" and c_sec["dias_taper"] > 0:
                inicio_taper_b = c_sec["_fecha"] - datetime.timedelta(days=c_sec["dias_taper"])
                if fecha_inicio >= inicio_taper_b or fecha_inicio <= c_sec["_fecha"] <= fecha_fin:
                    return "TAPER_B", carrera_rectora, secundarias_futuras, secundarias_semana, c_sec

        return None, carrera_rectora, secundarias_futuras, secundarias_semana, None

    def _inferir_mesociclo_dinamico(self, fecha_inicio, fecha_fin, carreras, mesociclo_previo, forzar_descarga):
        estado_especial, c_rectora, secundarias_futuras, secundarias_semana, c_taper = self._resolver_concurrencia(
            fecha_inicio, fecha_fin, carreras
        )

        if estado_especial == "TRANSICION":
            dias_pasados = (fecha_inicio - c_rectora["_fecha"]).days
            nom = c_rectora.get("nombre", c_rectora.get("tipo", "Competencia A"))
            directriz = (
                f"\n[MESOCICLO INFERIDO DINÁMICAMENTE: TRANSICION POST-COMPETENCIA ({nom})]\n"
                f"REGLA OBLIGATORIA: El atleta compitió hace {dias_pasados} días en un evento Prioridad A. "
                f"Aplica regeneración tisular y parasimpática estricta: volumen reducido al 50%, exclusivamente Z1 y Z2 baja, cero impacto articular intenso y cero series de umbral.\n"
            )
            return "TRANSICION", c_rectora, secundarias_futuras, secundarias_semana, None, directriz

        if not c_rectora:
            directriz = "\n[MESOCICLO INFERIDO: BASE GENERAL]\nSin carreras futuras. Mantén desarrollo aeróbico polarizado.\n"
            return "BASE", None, [], [], None, directriz

        if estado_especial in ("TAPER_A", "TAPER_B"):
            return estado_especial, c_rectora, secundarias_futuras, secundarias_semana, c_taper, ""

        f_rectora = c_rectora["_fecha"]
        dias_restantes_r = (f_rectora - fecha_inicio).days
        dias_taper_r = c_rectora["dias_taper"]
        dias_pre_taper = max(0, dias_restantes_r - dias_taper_r)
        semanas_pre_taper = (dias_pre_taper + 6) // 7

        nom_rectora = c_rectora.get("nombre", "Objetivo Principal")
        tipo_rectora = c_rectora.get("tipo", "General")
        meta_rectora = c_rectora.get("meta", "No especificada")

        if dias_pre_taper <= 28:
            nuevo_meso = "PEAK"
            foco = (
                f"Faltan {semanas_pre_taper} semanas para iniciar el Taper de {nom_rectora} ({tipo_rectora}). "
                f"Foco en especificidad competitiva absoluta hacia la meta ({meta_rectora}), tolerancia al ritmo de carrera y eficiencia metabólica."
            )
        elif dias_pre_taper <= 84:
            nuevo_meso = "BUILD"
            foco = (
                f"Faltan {semanas_pre_taper} semanas para el Taper de {nom_rectora} ({tipo_rectora}). "
                f"Foco en construcción de umbral de lactato (Z3/Z4), resistencia a la fatiga y progresión específica de volumen."
            )
        else:
            nuevo_meso = "BASE"
            foco = (
                f"Faltan {semanas_pre_taper} semanas para el Taper de {nom_rectora} ({tipo_rectora}). "
                f"Foco en base aeróbica extensiva (Z2), capilarización, economía mecánica y acondicionamiento de fuerza estructural."
            )

        bloque_texto = f"\n[MESOCICLO INFERIDO DINÁMICAMENTE: {nuevo_meso} -> {nom_rectora}]\nDIRECTRIZ DEL MESOCICLO: {foco}\n"

        if mesociclo_previo and mesociclo_previo != nuevo_meso and nuevo_meso in ["BASE", "BUILD", "PEAK"] and not forzar_descarga:
            es_maraton = "marat" in tipo_rectora.lower() or "42k" in tipo_rectora.lower()
            if es_maraton and nuevo_meso == "PEAK":
                protocolo_test = (
                    "Sustituye la sesión de calidad de carrera a pie (Martes o Miércoles) por un Test de Validación de Umbral: "
                    "Calentamiento 15m Z1/Z2 + 30m contrarreloj sostenido a máximo esfuerzo aeróbico (para actualizar LTHR y Pace umbral) + 10m Z1."
                )
            else:
                protocolo_test = (
                    "Esta semana se estrena el mesociclo. Programa tests de actualización de umbrales en días separados: "
                    "1) En Ciclismo (Martes): Test de FTP (20m máximo esfuerzo sostenido tras calentamiento). "
                    "2) En Natación (Miércoles): Test CSS (0.4km + 0.2km máxima velocidad sostenida con descanso completo). "
                    "3) En Carrera (Viernes): Test de 30m contrarreloj para determinar LTHR y Threshold Pace. "
                    "Mantén el resto de la semana estrictamente en Z1/Z2 para asegurar frescura en las mediciones."
                )
            bloque_texto += (
                f"\n[TRANSICIÓN DE MESOCICLO DETECTADA ({mesociclo_previo} -> {nuevo_meso}): SEMANA DE EVALUACIÓN ACTIVADA]\n"
                f"ORDEN OBLIGATORIA DE TEST: {protocolo_test}\n"
            )

        return nuevo_meso, c_rectora, secundarias_futuras, secundarias_semana, None, bloque_texto

    def _determinar_fase(self, macro_data, fecha_inicio, fecha_fin):
        carreras = macro_data.get("calendario_carreras", [])
        mesociclo_previo = macro_data.get("mesociclo_actual")

        forzar_descarga_por_fatiga = False
        try:
            contexto_csv = self.blob_manager.leer_texto(self.csv_file)
            if contexto_csv:
                lineas = contexto_csv.strip().split('\n')
                ultima_linea = [l for l in lineas if l.startswith("2026-") or l.startswith("2027-")]
                if ultima_linea:
                    partes = ultima_linea[-1].split(',') if ',' in ultima_linea[-1] else ultima_linea[-1].split()
                    tsb_actual = float(partes[3] if ',' in ultima_linea[-1] else partes[2])
                    if tsb_actual < -30.0:
                        logging.warning(f"[Alerta Fisiológica] TSB crítico detectado ({tsb_actual}). Forzando fase de DESCARGA por sobrecarga.")
                        forzar_descarga_por_fatiga = True
        except Exception as e:
            logging.error(f"[Error leyendo CSV para fatiga] No se pudo evaluar el TSB: {e}")

        nuevo_meso, carrera_rectora, secundarias_futuras, secundarias_semana, carrera_taper, bloque_mesociclo = self._inferir_mesociclo_dinamico(
            fecha_inicio, fecha_fin, carreras, mesociclo_previo, forzar_descarga_por_fatiga
        )

        modelo = macro_data.get("modelo", "2x1")
        partes_modelo = modelo.split('x')
        semanas_carga = int(partes_modelo[0])
        semanas_descarga = int(partes_modelo[1]) if len(partes_modelo) > 1 else 1
        total_semanas_ciclo = semanas_carga + semanas_descarga

        semana_a_ejecutar = macro_data.get("semana_proxima", macro_data.get("semana_actual", 1))

        if forzar_descarga_por_fatiga or nuevo_meso == "TRANSICION":
            fase_micro = "DESCARGA"
            semana_a_ejecutar = semanas_carga + 1
        elif mesociclo_previo != nuevo_meso and nuevo_meso in ["BASE", "BUILD", "PEAK"]:
            fase_micro = "CARGA"
            semana_a_ejecutar = 1
        elif semana_a_ejecutar > semanas_carga:
            fase_micro = "DESCARGA"
            if semana_a_ejecutar > total_semanas_ciclo:
                semana_a_ejecutar = semanas_carga + 1
        else:
            fase_micro = "CARGA"

        semana_proxima_num = semana_a_ejecutar + 1

        if semana_proxima_num > total_semanas_ciclo:
            semana_proxima_num = 1
            fase_proxima = "CARGA"
        elif semana_proxima_num > semanas_carga:
            fase_proxima = "DESCARGA"
        else:
            fase_proxima = "CARGA"

        if nuevo_meso in ["TAPER_A", "TAPER_B", "TRANSICION"]:
            fase_final_ejecucion = nuevo_meso
        else:
            fase_final_ejecucion = fase_micro

        macro_data["mesociclo_actual"] = nuevo_meso
        macro_data["semana_actual"] = semana_a_ejecutar
        macro_data["semana_actual_desc"] = fase_final_ejecucion
        macro_data["semana_proxima"] = semana_proxima_num
        macro_data["semana_proxima_desc"] = fase_proxima

        return (
            fase_final_ejecucion,
            nuevo_meso,
            carrera_rectora,
            secundarias_futuras,
            secundarias_semana,
            carrera_taper,
            bloque_mesociclo,
            macro_data,
        )

    def generar_entrenamientos(self):
        logging.info("\n>>> INICIANDO MOTOR DE GENERACIÓN DE WORKOUTS <<<")

        hoy_date = datetime.date.today()
        hoy_str = hoy_date.isoformat()

        lock_existente = self.blob_manager.leer_texto(self.lock_file)
        if lock_existente:
            if hoy_str in lock_existente or "progreso" in lock_existente.lower():
                logging.warning(f"[Lock] Ya existe un registro de ejecución o un proceso activo para hoy ({hoy_str}). Abortando preventivamente.")
                return
            else:
                logging.info("[Lock] Purgando candado fosilizado de días anteriores...")
                self.blob_manager.eliminar_archivo(self.lock_file)

        # BLOQUEO OPTIMISTA: Declarar intención antes de gastar recursos de red
        self.blob_manager.guardar_texto(self.lock_file, f"Pipeline en progreso para el {hoy_str}")
        logging.info("[Lock] Candado preventivo de ejecución inyectado en Azure.")

        # Calcular ventana de planificación ANTES de evaluar fases y concurrencia
        dias_es = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
        dia_str = dias_es[hoy_date.weekday()]

        if hoy_date.weekday() == 6:
            # Ejecución automatizada dominical: planificar próxima semana (Lunes a Domingo)
            fecha_inicio = hoy_date + datetime.timedelta(days=1)
            fecha_fin = fecha_inicio + datetime.timedelta(days=6)
            texto_rango = f"desde mañana Lunes {fecha_inicio.isoformat()} hasta el domingo {fecha_fin.isoformat()}"
            regla_prohibicion_fecha = f"PROHIBIDO generar sesiones para el día de hoy ({hoy_str}) o fechas anteriores a {fecha_inicio.isoformat()}."
        else:
            # Ejecución de bypass manual (mitad de semana)
            fecha_inicio = hoy_date
            fecha_fin = hoy_date + datetime.timedelta(days=6 - hoy_date.weekday())
            texto_rango = f"desde hoy {dia_str} {hoy_str} hasta el domingo {fecha_fin.isoformat()}"
            regla_prohibicion_fecha = f"PROHIBIDO generar sesiones para fechas anteriores a {fecha_inicio.isoformat()} o posteriores a {fecha_fin.isoformat()}."

        macro_str = self.blob_manager.leer_texto(self.macro_file)
        if not macro_str:
            logging.error(f"[Error Crítico] Archivo {self.macro_file} no encontrado en Azure.")
            return

        macro_data = json.loads(macro_str)
        (
            fase,
            meso_actual,
            carrera_rectora,
            secundarias_futuras,
            secundarias_semana,
            carrera_taper,
            bloque_mesociclo,
            nuevo_macro_data,
        ) = self._determinar_fase(macro_data, fecha_inicio, fecha_fin)

        nombre_rectora = carrera_rectora.get("nombre", "Temporada") if carrera_rectora else "Temporada"
        logging.info(f"[Mesociclo Inferido] {meso_actual} | [Fase Microciclo] {fase} | [Carrera Rectora] {nombre_rectora}")

        self.blob_manager.guardar_texto(self.macro_file, json.dumps(nuevo_macro_data, indent=4))

        system_prompt = self.blob_manager.leer_texto(self.system_prompt_file)
        manifiesto = self.blob_manager.leer_texto(self.manifest_file)
        contexto_csv = self.blob_manager.leer_texto(self.csv_file)

        if not contexto_csv:
            logging.error(f"[Error Crítico] No se encontró {self.csv_file}. Abortando.")
            return

        # Construcción de bloque de calendario jerarquizado (Rectora vs Secundarias)
        bloque_calendario = "\n[CARRERA RECTORA DEL MESOCICLO]\n"
        if carrera_rectora:
            bloque_calendario += (
                f"- {carrera_rectora.get('fecha')}: {carrera_rectora.get('nombre', 'Evento')} "
                f"[{carrera_rectora.get('tipo', 'General')}] (Prioridad {carrera_rectora.get('prioridad')}). "
                f"Ventana prep: {carrera_rectora.get('semanas_prep')} semanas. "
                f"Taper: {carrera_rectora.get('dias_taper')} días. "
                f"Meta: {carrera_rectora.get('meta', 'No especificada')}. "
                f"Características: {carrera_rectora.get('descripcion', 'Sin descripción específica.')}\n"
                "REGLA DE RECTORÍA: Aplica la cuota de natación (Regla 17.2), el pacing objetivo y la especificidad topográfica "
                "EXCLUSIVAMENTE en función de esta CARRERA RECTORA.\n"
            )
        else:
            bloque_calendario += "No hay competencias próximas registradas. Aplica entrenamiento de base y desarrollo general.\n"

        if secundarias_futuras:
            bloque_calendario += "\n[EVENTOS SECUNDARIOS EN CONCURRENCIA (SUBORDINADOS A LA RECTORÍA)]\n"
            for c_sec in secundarias_futuras:
                bloque_calendario += (
                    f"- {c_sec.get('fecha')}: {c_sec.get('nombre', 'Evento')} "
                    f"[{c_sec.get('tipo', 'General')}] (Prioridad {c_sec.get('prioridad')}, Taper {c_sec.get('dias_taper')}d). "
                    f"Meta: {c_sec.get('meta', 'Entrenamiento con dorsal')}.\n"
                )
            bloque_calendario += (
                "PROHIBIDO alterar la cuota semanal de natación o el foco del mesociclo por eventos secundarios Prioridad B o C.\n"
            )

        # Directiva explícita si cae una carrera secundaria Prioridad C dentro de esta semana
        bloque_evento_c_semana = ""
        eventos_c_semana = [c for c in secundarias_semana if c.get("prioridad") == "C"]
        if eventos_c_semana:
            for c_c in eventos_c_semana:
                bloque_evento_c_semana += (
                    f"\n[EVENTO SECUNDARIO PRIORIDAD C ESTA SEMANA: {c_c.get('nombre')} ({c_c.get('fecha')})]\n"
                    f"REGLA DE CONCURRENCIA: El atleta correrá {c_c.get('nombre')} [{c_c.get('tipo')}] el {c_c.get('fecha')} "
                    f"estrictamente como ENTRENAMIENTO CON DORSAL (CERO taper semanal). "
                    f"Mantén el volumen y foco de lunes a viernes orientado a {nombre_rectora}, evitando sesiones Z4+ en las 24h previas al {c_c.get('fecha')}. "
                    f"NO programes sesiones de entrenamiento el día {c_c.get('fecha')} (ese evento sustituye la tirada larga o brick).\n"
                )

        evento_taper = carrera_taper if carrera_taper else carrera_rectora
        nombre_taper = evento_taper.get("nombre", "Competencia") if evento_taper else "Competencia"
        tipo_taper = evento_taper.get("tipo", "General") if evento_taper else "General"
        meta_taper = evento_taper.get("meta", "No especificada") if evento_taper else "No especificada"

        directriz_fase = ""
        if fase == "CARGA":
            directriz_fase = "\n[FASE DEL MICROCICLO: CARGA]\nAplica sobrecarga progresiva respetando las métricas de fatiga y el foco del mesociclo inferido. Aumenta volumen o intensidad respecto al bloque anterior.\n"
        elif fase == "DESCARGA":
            bloque_calendario = "\n[CALENDARIO ENMASCARADO POR SEGURIDAD]\nEl calendario futuro se oculta para forzar concentración absoluta en la disipación de fatiga actual.\n"
            bloque_mesociclo = "\n[MESOCICLO ENMASCARADO: RECUPERACIÓN ABSOLUTA]\nDIRECTRIZ DEL MESOCICLO: Anula cualquier prioridad competitiva. Regeneración tisular y nerviosa estricta.\n"
            directriz_fase = "\n[FASE: DESCARGA ESTRICTA]\nREGLA MATEMÁTICA INNEGOCIABLE: El volumen TOTAL de la semana será MÁXIMO 7 horas. Sesiones de ciclismo truncadas a 1h30m. Trote truncado a 45m. INTENSIDAD BLOQUEADA: 100% en Z1 y Z2. PROHIBIDO generar intervalos en Z3, Z4 o Z5.\n"
        elif fase == "TRANSICION":
            directriz_fase = "\n[FASE DEL MICROCICLO: TRANSICIÓN POST-CARRERA]\nREGLA OBLIGATORIA: Semana de recuperación profunda post-competencia. Prohibido cualquier bloque en Z3, Z4 o Z5.\n"
        elif fase == "TAPER_A":
            directriz_fase = f"\n[FASE ESTRATÉGICA: TAPER PROFUNDO PARA {nombre_taper} ({tipo_taper})]\nREGLA OBLIGATORIA: Reduce el volumen de resistencia drásticamente (50%), pero MANTÉN LA INTENSIDAD. Debes incluir intervalos cortos al ritmo de la meta ({meta_taper}) enfocado en {tipo_taper}. Mantén la tensión neuromuscular sin fatiga residual.\n"
        elif fase == "TAPER_B":
            directriz_fase = f"\n[FASE ESTRATÉGICA: MICRO-TAPER PARA {nombre_taper} ({tipo_taper})]\nREGLA OBLIGATORIA: Mantén el volumen y estructura normal de lunes a miércoles orientados a la CARRERA RECTORA ({nombre_rectora}). Solo a partir del jueves reduce drásticamente el volumen y carga de las sesiones previas al evento {nombre_taper} ({evento_taper.get('fecha')}). Mantén activaciones cortas al ritmo de {meta_taper} y NO programes entrenamientos el día del evento.\n"

        anclaje_temporal = (
            f"\n[RELOJ DEL SISTEMA]\n"
            f"CRÍTICO: Hoy es {dia_str}, {hoy_str}. "
            f"Genera la matriz de entrenamientos ESTRICTAMENTE {texto_rango}. "
            f"{regla_prohibicion_fecha}\n"
        )

        prompt_final = (
            f"{system_prompt}{anclaje_temporal}{bloque_calendario}"
            f"{bloque_mesociclo}{bloque_evento_c_semana}{directriz_fase}\n"
            f"{manifiesto}\n\n[DATOS BIOMÉTRICOS Y DE RENDIMIENTO ACTUALES]\n{contexto_csv}"
        )

        logging.info(f"[Conexión] Solicitando inferencia a {self.model_version} (Thinking: {self.thinking_level} | Prompt de {len(prompt_final)} caracteres)...")

        try:
            response = self.client.models.generate_content(
                model=self.model_version,
                contents=prompt_final,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    thinking_config=types.ThinkingConfig(thinking_level=self.thinking_level)
                )
            )

            if not response.text:
                logging.error("[Error] Gemini devolvió una respuesta completamente vacía.")
                return

            logging.info("[Depuración] Parseando JSON...")
            workouts = json.loads(response.text)

            logging.info(f"[Resultado] Gemini generó {len(workouts)} sesiones de entrenamiento.")

            if len(workouts) == 0:
                logging.warning("\n[ALERTA] La IA devolvió un array vacío []. El modelo colapsó con las reglas.")
                logging.warning(f"Respuesta cruda del modelo:\n{response.text}")
                return

            guardados = 0
            for workout in workouts:
                fecha = workout.get("start_date_local", "").split("T")[0]
                deporte = workout.get("type", "Unknown")
                timestamp = int(datetime.datetime.now().timestamp())
                nombre_archivo = f"workouts_ia/{fecha}_{deporte}_{timestamp}.json"

                exito = self.blob_manager.guardar_texto(nombre_archivo, json.dumps(workout, indent=4))
                if exito:
                    logging.info(f"[Upload OK] Subido a Azure -> {nombre_archivo}")
                    guardados += 1
                else:
                    logging.error(f"[Upload FAIL] Falló la subida de {nombre_archivo} a Azure.")

            self.blob_manager.guardar_texto(self.lock_file, f"Pipeline ejecutado exitosamente el {hoy_str}")
            logging.info(f"[Lock] Archivo de estado {self.lock_file} registrado en Azure.")

            logging.info(f"\n>>> PROCESO FINALIZADO: {guardados}/{len(workouts)} archivos inyectados en la nube. <<<")

        except json.JSONDecodeError:
            logging.error("[Error Crítico] Gemini no devolvió un JSON válido. Respuesta cruda:")
            logging.error(response.text)
        except Exception as e:
            logging.error(f"[Error Fatal] Falla en la ejecución de la IA: {e}")


if __name__ == "__main__":
    generador = IntervalsWorkoutGenerator()
    generador.generar_entrenamientos()