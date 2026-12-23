#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monitor de citas DIAN -> aviso por WhatsApp (CallMeBot) y por correo.

Busca: Persona Natural + Videoatencion + Devoluciones en
https://agendamiento.dian.gov.co/

POR QUE CAMBIO (dic 2026)
  GitHub casi nunca respetaba el "cada 5 minutos": en la practica el bot
  corria 2 o 3 veces al dia, y muchas de esas veces caia "fuera de ventana"
  y no consultaba. Ademas el filtro "Bogot" exigia que el nombre del tramite
  dijera Bogota, cosa que la DIAN no pone, asi que podia callar avisos.

COMO FUNCIONA AHORA
  - GitHub arranca una ronda cada media hora (si alguna se retrasa, la otra
    cubre). Cada ronda se queda viva ~55 minutos y consulta cada 5 minutos,
    todos los dias, a toda hora.
  - Consulta por HTTP igual que lo hace la propia pagina (sin navegador):
      GET /  -> token anticsrf (un solo uso)
      POST /Player.aspx/ObtenerConfiguracion -> token cifrado (1 vez por ronda)
      POST /Player.aspx/ValidadorValidar     -> Encontrado true/false
  - Si HAY cita: WhatsApp + correo. Repite el aviso maximo cada 15 min
    mientras siga abierta.
  - Si la DIAN falla/bloquea: queda en el registro; el correo diario lo cuenta
    (antes se mandaba un correo por hora, era demasiado).
  - Todos los dias ~7:00 am: correo "sigo activo" con el resumen del dia.
"""

import json, os, re, sys, time, random, smtplib, ssl, urllib.parse
import html as htmllib
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText

import requests

BASE = "https://agendamiento.dian.gov.co"
RUTA_RECURSOS = "Recursos/CitasDIAN/"

TIPO_PERSONA = os.environ.get("DIAN_TIPO_PERSONA", "1")    # 1 = Persona Natural
TIPO_ATENCION = os.environ.get("DIAN_TIPO_ATENCION", "2")  # 2 = Videoatencion
CATEGORIA = os.environ.get("DIAN_CATEGORIA", "13")         # 13 = Devoluciones

WA_PHONE = os.environ.get("CALLMEBOT_PHONE", "").strip()
WA_APIKEY = os.environ.get("CALLMEBOT_APIKEY", "").strip()
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").replace(" ", "").strip()
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465"))
# Sin EMAIL_TO, los correos le llegan a la misma cuenta que los envia (la de Andres).
EMAIL_TO = os.environ.get("EMAIL_TO", "").strip() or SMTP_USER

MODO = os.environ.get("MODO", "vigilar").strip() or "vigilar"   # vigilar | prueba | prueba_aviso | prueba_correo | revisar_numero | latido
INTERVALO_SEG = int(os.environ.get("INTERVALO_MIN", "5")) * 60
DURACION_SEG = int(os.environ.get("DURACION_MIN", "55")) * 60
REPETIR_AVISO_SEG = 15 * 60
FALLOS_ANTES_DE_AVISAR = 4
TIMEOUT = 60

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BOGOTA = timezone(timedelta(hours=-5))


def ahora():
    return datetime.now(BOGOTA).strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    print("[{}] {}".format(ahora(), msg), flush=True)


class Bloqueado(Exception):
    pass


_DETALLE_YA = set()


def detalle_bloqueo(r):
    """Deja en el registro quien bloquea (firewall, pais, etc.) para diagnosticar.
    Una sola vez por ronda y por tipo de respuesta, para no llenar el registro."""
    clave = (r.status_code, len(r.text) // 500)
    if clave in _DETALLE_YA:
        return
    _DETALLE_YA.add(clave)
    try:
        ip = requests.get("https://api.ipify.org", timeout=10).text.strip()
    except Exception:
        ip = "?"
    cab = {k: v for k, v in r.headers.items()
           if k.lower() in ("server", "via", "x-cache", "x-iinfo", "cf-ray", "x-azure-ref",
                            "x-cdn", "akamai-grn", "x-amz-cf-id", "content-type", "set-cookie")}
    cuerpo = re.sub(r"\s+", " ", r.text[:600])
    titulo = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.I | re.S)
    log("Respuesta inesperada HTTP {} desde IP {} | url final {} | titulo {} | cabeceras {} | {} bytes | cuerpo: {}".format(
        r.status_code, ip, r.url, limpiar(titulo.group(1)) if titulo else "-", cab, len(r.text), cuerpo))


# --------------------------------------------------------------------------- DIAN
class DianClient:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "es-CO,es;q=0.9"})
        self._enc_token = None

    def _anticsrf(self):
        r = self.s.get(BASE + "/", timeout=TIMEOUT)
        if r.status_code in (403, 429):
            detalle_bloqueo(r)
            raise Bloqueado("GET / devolvio HTTP {}".format(r.status_code))
        r.raise_for_status()
        if "mantenimiento" in (r.url or "").lower():
            texto = limpiar(re.sub(r"<(script|style)[^>]*>.*?</\1>|<[^>]+>", " ", r.text, flags=re.S | re.I))
            log("La DIAN muestra pagina de mantenimiento: {}".format(texto[:400]))
            raise RuntimeError("la pagina de citas de la DIAN esta en mantenimiento")
        m = re.search(r'name="anticsrf"[^>]*value="([^"]+)"', r.text) or \
            re.search(r'value="([^"]+)"[^>]*name="anticsrf"', r.text)
        if not m:
            detalle_bloqueo(r)
            raise RuntimeError("No se encontro el token anticsrf en el HTML")
        return m.group(1)

    def _post(self, metodo, payload):
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": BASE + "/",
            "Origin": BASE,
            "RequestVerificationToken": self._anticsrf(),
            "g-recaptcha-response": "",
        }
        r = self.s.post("{}/Player.aspx/{}".format(BASE, metodo), headers=headers,
                        data=json.dumps(payload), timeout=TIMEOUT)
        if r.status_code in (403, 429):
            raise Bloqueado("{} devolvio HTTP {}: {}".format(metodo, r.status_code, r.text[:120]))
        if r.status_code != 200:
            raise RuntimeError("{} devolvio HTTP {}: {}".format(metodo, r.status_code, r.text[:200]))
        outer = r.json()
        return json.loads(outer["d"]) if isinstance(outer.get("d"), str) else outer["d"]

    def token_cifrado(self):
        if not self._enc_token:
            data = self._post("ObtenerConfiguracion", {"rutaRecurso": RUTA_RECURSOS, "nombreRecurso": ""})
            raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            m = re.search(r'"ConfiguracionServicioRestEncriptado"\s*:\s*"([^"]+)"', raw)
            if not m:
                raise RuntimeError("No se encontro ConfiguracionServicioRestEncriptado")
            self._enc_token = m.group(1)
        return self._enc_token

    def _configuracion(self):
        return {
            "ConfiguracionServicioRestEncriptado": self.token_cifrado(),
            "ControlesGeolocalizacion": [],
            "FormatoCitas": "{cita.codigo}    {cita.fecha}    {cita.Oficina.Nombre}    img/icono1.png    img/icono2.png    img/icono3.png",
            "IdPais": 1, "DistanciaMinima": 0, "TopOficinasCercanas": 0,
            "FormatoEncabezadoOficina": "", "FormatoOficina": "{0}", "ModoWebPlayer": True,
            "Archivo": {"Ruta": RUTA_RECURSOS, "FechaActualizacion": "2026-09-09T12:19:00.5196151-05:00"},
            "TipoPolitica": 0, "ObtenerEspecialidadesVirtuales": False,
            "ObtenerEspecialidadesPresenciales": False, "GenerarTurno": False,
        }

    def consultar_tramites(self):
        """Lista de tramites con cupo. Lista vacia = no hay cita."""
        cita = {
            "CodigoCita": None, "CodigoCitaModificada": None,
            "Cola": {"IdEspecialidad": "0", "Nombre": None},
            "TipoEspecialidad": {"IdTipoEspecialidad": int(TIPO_ATENCION),
                                 "Nombre": "Virtual" if TIPO_ATENCION == "2" else "Presencial"},
            "Oficina": {"IdOficina": "001", "Nombre": None, "Latitud": 0, "Longitud": 0},
            "UsuarioCliente": {"IdTipoCliente": TIPO_PERSONA, "IdTipoDocumento": 0, "Nombre": None,
                               "Apellido": None, "NumeroDocumento": None, "CorreoElectronico": None,
                               "Celular": None, "Telefono": None, "Direccion": None, "IdCiudad": 0,
                               "IdEstado": 0, "AceptaPoliticaDatos": False},
            "Fecha": "2001-01-01T17:00:00.000Z", "Hora": "2001-01-01T17:00:00.000Z",
            "IdAgenda": 0, "Estado": {"IdEstado": 0, "Nombre": None},
            "Funcionario": {"NombreAMostrar": None, "Id": None},
            "Archivo": None, "CamposAdicionales": None, "EsFlujoCitaCreacion": "true",
        }
        payload = {
            "nombre": "ValidadorDatos.CitasWeb",
            "configuracion": self._configuracion(),
            "respuestaBase": {
                "Fuente": "Validador", "Encontrado": False,
                "DetalleAdicional": "manejadorEncontroColas",
                "ObjetosEncontrados": [json.dumps(cita), "Nombre", TIPO_PERSONA, CATEGORIA, TIPO_ATENCION],
                "Recurso": "CitasDIAN",
            },
        }
        data = self._post("ValidadorValidar", payload)
        detalle = data.get("DetalleAdicional")
        if not data.get("Encontrado"):
            if detalle not in ("manejadorNoEncontroColas", None, ""):
                log("Respuesta rara de la DIAN: {} / {}".format(detalle, data.get("ErrorString")))
            return []
        grupos = data.get("ObjetosEncontrados") or []
        items = grupos[0] if grupos and isinstance(grupos[0], list) else grupos
        nombres = [limpiar(x.get("Nombre", "")) for x in items if isinstance(x, dict)]
        return nombres or ["(la DIAN dice que hay cupo; abre la pagina para ver el tramite)"]


def limpiar(txt):
    return htmllib.unescape(re.sub(r"\s+", " ", str(txt))).strip()


# --------------------------------------------------------------------------- avisos
def enviar_whatsapp(texto):
    if not WA_PHONE or not WA_APIKEY:
        log("WhatsApp: faltan CALLMEBOT_PHONE / CALLMEBOT_APIKEY")
        return False
    url = "https://api.callmebot.com/whatsapp.php?" + urllib.parse.urlencode(
        {"phone": WA_PHONE, "text": texto, "apikey": WA_APIKEY})
    for intento in range(1, 4):
        try:
            r = requests.get(url, timeout=40)
            cuerpo = r.text[:300]
            if r.status_code == 200 and "invalid" not in cuerpo.lower() and "error" not in cuerpo.lower():
                log("WhatsApp enviado.")
                return True
            log("CallMeBot HTTP {} (intento {}): {}".format(r.status_code, intento, cuerpo))
        except Exception as e:
            log("Error WhatsApp (intento {}): {}".format(intento, e))
        time.sleep(5 * intento)
    return False


def enviar_correo(asunto, texto):
    if not (SMTP_USER and SMTP_PASS and EMAIL_TO):
        log("Correo: faltan SMTP_USER / SMTP_PASS")
        return False
    msg = MIMEText(texto, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = asunto, SMTP_USER, EMAIL_TO
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=40) as s:
            s.login(SMTP_USER, SMTP_PASS)
            s.sendmail(SMTP_USER, [x.strip() for x in EMAIL_TO.split(",")], msg.as_string())
        log("Correo enviado a {}.".format(EMAIL_TO))
        return True
    except Exception as e:
        log("Error correo: {}".format(e))
        return False


def avisar(asunto, texto):
    w = enviar_whatsapp("*{}*\n\n{}".format(asunto, texto))
    c = enviar_correo(asunto, texto)
    return w or c


# --------------------------------------------------------------------------- main
def una_consulta(cliente):
    for intento in range(1, 3):
        try:
            return cliente.consultar_tramites()
        except Bloqueado:
            raise
        except Exception as e:
            log("Consulta intento {} fallo: {}".format(intento, e))
            cliente._enc_token = None
            if intento == 1:
                time.sleep(10)
            else:
                raise


def main():
    if MODO == "revisar_numero":
        # No envia nada. Solo los 2 ultimos digitos: el registro es publico.
        digitos = re.sub(r"\D", "", WA_PHONE)
        log("WhatsApp guardado: {} digitos, termina en {} | clave: {}".format(
            len(digitos), digitos[-2:] or "-", "si" if WA_APIKEY else "falta"))
        return 0

    if MODO == "prueba_aviso":
        ok = avisar("Prueba bot DIAN", "Si te llega esto, los avisos funcionan. ({})".format(ahora()))
        return 0 if ok else 1

    if MODO == "prueba_correo":
        ok = enviar_correo("Prueba bot DIAN",
                           "Si te llega esto, los correos del bot funcionan. ({})\n\n{}/".format(ahora(), BASE))
        return 0 if ok else 1

    if MODO == "latido":
        cliente = DianClient()
        try:
            t = una_consulta(cliente)
            estado = "La DIAN respondio bien. " + ("HAY CUPO: " + ", ".join(t) if t else "Sin citas de devoluciones por ahora.")
        except Exception as e:
            estado = "OJO: la DIAN no respondio en esta prueba ({}).".format(e)
        enviar_correo("Bot DIAN activo ({})".format(ahora()[:10]),
                      "El bot sigue revisando cada 5 minutos, 24/7.\n{}\n\nhttps://agendamiento.dian.gov.co/".format(estado))
        return 0

    time.sleep(random.uniform(0, 8))
    inicio = time.time()
    cliente = DianClient()
    fallos = 0
    ultimo_aviso = 0
    n = 0

    while True:
        t0 = time.time()
        n += 1
        try:
            tramites = una_consulta(cliente)
            fallos = 0
            log("Consulta {}: {}".format(n, tramites if tramites else "sin cupo"))
            if tramites and time.time() - ultimo_aviso >= REPETIR_AVISO_SEG:
                lineas = "\n".join("- " + t for t in tramites)
                if avisar("HAY CITA EN LA DIAN - DEVOLUCIONES",
                          "Tramites con cupo:\n{}\n\nAgenda ya: https://agendamiento.dian.gov.co/\n"
                          "Ruta: Agendar cita > Persona Natural > Videoatencion > Devoluciones\n({})"
                          .format(lineas, ahora())):
                    ultimo_aviso = time.time()
        except Exception as e:
            fallos += 1
            log("Fallo {} seguido: {}".format(fallos, e))
            cliente = DianClient()
            # Ya no se manda correo de falla en cada ronda (llegaba uno por hora).
            # El resumen diario de las 7 am dice si la DIAN no respondio.

        if MODO == "prueba":
            return 0 if fallos == 0 else 1
        if time.time() - inicio + INTERVALO_SEG > DURACION_SEG:
            log("Fin de la ronda ({} consultas).".format(n))
            return 0
        time.sleep(max(15, INTERVALO_SEG - (time.time() - t0) + random.uniform(-10, 10)))


if __name__ == "__main__":
    sys.exit(main())
