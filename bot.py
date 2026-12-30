"""
Migrador de servidores de Discord.

Copia roles, categorías, canales, permisos, mensajes, archivos, hilos, foros y
emojis a otro servidor, y guarda un respaldo ordenado en la carpeta "respaldo".

Uso (siempre escribiendo en el servidor de ORIGEN):
  !copiar ID_DESTINO     BORRA todos los canales del destino y copia desde cero
  !continuar ID_DESTINO  sigue una copia que se cortó, sin borrar lo copiado
                         (si se cortó borrando, termina de borrar lo que confirmaste)

  !contar ID_DESTINO     solo lee: cuántos canales hay de verdad y quién los creó
  !enviar ID_CANAL       manda archivos, audios y mensajes reenviados a ese canal
                         (sin ID, te lo pide); hasta 10 archivos por mensaje
  !enviarmsg ID_CANAL texto...  envía el texto escrito después del ID a ese canal

Los archivos que pesan demasiado para el destino no generan aviso: quedan en
respaldo/SERVIDOR/pesados/CATEGORÍA/CANAL.

Configura DISCORD_TOKEN y GUILD_ID (ID del servidor de ORIGEN). Los comandos
solo se aceptan en ese servidor. El destino se indica en cada comando.
Pueden usarlos quienes tengan Administrador en los DOS servidores, sean o no
los dueños.
"""

import asyncio
import io
import json
import os
import re
import sys
import time
import traceback
from collections import Counter
from datetime import timedelta
from pathlib import Path

import discord
from discord.ext import commands

BASE = Path(os.getenv("BOT_DATA_DIR", Path(__file__).resolve().parent)).resolve()
BASE.mkdir(parents=True, exist_ok=True)

# GUILD_ID identifica el servidor de ORIGEN. Los comandos solo se aceptan allí.
GUILD_ID_RAW = os.getenv("GUILD_ID", "").strip()
if not GUILD_ID_RAW:
    raise RuntimeError("Falta GUILD_ID: indica el ID del servidor de ORIGEN.")
try:
    GUILD_ID = int(GUILD_ID_RAW)
except ValueError as exc:
    raise RuntimeError("GUILD_ID debe contener únicamente el ID numérico del servidor de ORIGEN.") from exc
if GUILD_ID <= 0:
    raise RuntimeError("GUILD_ID debe ser un ID numérico válido y positivo.")

MAX_POR_MENSAJE = 24 * 1024 * 1024  # total de archivos juntos en un mensaje
SIN_PINGS = discord.AllowedMentions.none()  # lo copiado no notifica a nadie
# Cuántas cosas hace a la vez. Si Discord pide ir más lento, discord.py espera solo.
BORRAR_A_LA_VEZ = 15
CREAR_A_LA_VEZ = 5  # categorías que se llenan a la vez
COPIAR_A_LA_VEZ = 10  # canales e hilos
MAX_ARCHIVOS = 10  # archivos por mensaje: el máximo que deja Discord
TIPOS = {0: "texto", 2: "voz", 4: "categoría", 5: "anuncios", 13: "escenario",
         15: "foro", 16: "multimedia"}

# Que un emoji en el nombre de un canal no rompa la consola de Windows
for salida in (sys.stdout, sys.stderr):
    if hasattr(salida, "reconfigure"):
        salida.reconfigure(errors="replace")

intents = discord.Intents.default()
intents.message_content = True  # actívalo también en el Developer Portal
bot = commands.Bot(command_prefix="!", intents=intents)
candado = asyncio.Lock()


@bot.check
async def solo_servidor_origen_configurado(ctx):
    """Acepta comandos únicamente en el servidor indicado por GUILD_ID."""
    if ctx.guild is None:
        return False
    if ctx.guild.id != GUILD_ID:
        await ctx.send(
            f"❌ Este bot está configurado para aceptar comandos solo en el servidor "
            f"de origen `{GUILD_ID}`."
        )
        return False
    return True


def limpiar(nombre, largo=30):
    """Nombre válido para carpetas y archivos en Windows, Mac y Linux."""
    nombre = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nombre).strip(" .")
    return nombre[:largo].rstrip(" .") or "sin_nombre"


def limpiar_archivo(nombre):
    ruta = Path(limpiar(nombre, 200))
    return ruta.stem[:40] + ruta.suffix[:12]


class Progreso:
    """Recuerda lo ya copiado para continuar si algo se corta."""

    def __init__(self, id_origen, id_destino):
        self.ruta = BASE / f"progreso_{id_origen}_{id_destino}.json"
        self.datos = {"roles": {}, "canales": {}, "ultimo": {}}
        if self.ruta.exists():
            self.datos = json.loads(self.ruta.read_text(encoding="utf-8"))
        self.fallos = 0

    def guardar(self):
        temporal = self.ruta.with_suffix(".tmp")
        temporal.write_text(json.dumps(self.datos), encoding="utf-8")
        temporal.replace(self.ruta)

    def fallo(self, texto):
        self.fallos += 1
        print("  ERROR:", texto)
        with open(BASE / "errores.txt", "a", encoding="utf-8") as archivo:
            archivo.write(texto + "\n")


async def buscar(guild, id_guardado):
    """El canal o hilo que ya se creó en el destino, si todavía existe."""
    if not id_guardado:
        return None
    try:
        return guild.get_channel_or_thread(id_guardado) or await guild.fetch_channel(id_guardado)
    except discord.NotFound:
        return None


# ---------- 0. Vaciar el destino ----------

async def confirmar_borrado(ctx, origen, destino):
    aviso = (f"⚠️ Voy a **BORRAR para siempre** los {len(destino.channels)} canales y categorías de "
             f"**{destino.name}** ({destino.member_count} miembros), con todos sus mensajes "
             f"y archivos, y copiar ahí **{origen.name}** ({origen.member_count} miembros).")
    if (destino.member_count or 0) > (origen.member_count or 0):
        aviso += ("\n🚨 El servidor que se va a borrar tiene MÁS miembros que este. "
                  "¿Seguro que no están al revés?")
    await ctx.send(aviso + "\nPara confirmar escribe `BORRAR TODO` (tienes 60 segundos).")
    try:
        respuesta = await bot.wait_for(
            "message", timeout=60,
            check=lambda m: m.author == ctx.author and m.channel == ctx.channel)
    except asyncio.TimeoutError:
        return False
    return respuesta.content == "BORRAR TODO"


async def borrar_canales(destino, progreso):
    """Borra solo los canales confirmados con !copiar. Se puede retomar."""
    pendientes = set(progreso.datos["por_borrar"])
    canales = [c for c in destino.channels if c.id in pendientes]
    protegidos = []
    turnos = asyncio.Semaphore(BORRAR_A_LA_VEZ)

    async def borrar(canal):
        async with turnos:
            print(f"Borrando {canal.name}")
            try:
                await canal.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as e:  # p. ej. reglas/avisos de un servidor Comunidad
                print(f"  Por ahora no se puede borrar: {e}")
                protegidos.append(canal.id)

    # primero los canales y al final las categorías
    canales.sort(key=lambda c: isinstance(c, discord.CategoryChannel))
    resultados = await asyncio.gather(*map(borrar, canales), return_exceptions=True)
    for error in resultados:
        if isinstance(error, Exception):
            raise error  # por_borrar sigue guardado: !continuar termina el borrado
    progreso.datos.update(protegidos=protegidos, por_borrar=[])
    progreso.guardar()


async def borrar_protegidos(origen, destino, progreso):
    """Pasa reglas y avisos de Comunidad a los canales copiados y borra los viejos."""
    pendientes = progreso.datos.get("protegidos", [])
    if not pendientes:
        return
    cambios = {}
    for ajuste in ("rules_channel", "public_updates_channel"):
        original = getattr(origen, ajuste)
        if original:
            nuevo = destino.get_channel(progreso.datos["canales"].get(str(original.id), 0))
            if isinstance(nuevo, discord.TextChannel):
                cambios[ajuste] = nuevo
    try:
        if cambios:
            await destino.edit(**cambios)
    except discord.HTTPException as e:
        progreso.fallo(f"No se pudieron cambiar los canales de Comunidad: {e}")
    quedan = []
    for id_canal in pendientes:
        canal = await buscar(destino, id_canal)
        if canal:
            try:
                await canal.delete()
            except discord.HTTPException as e:
                quedan.append(id_canal)
                progreso.fallo(f"Borra a mano #{canal.name} en el destino: {e}")
    progreso.datos["protegidos"] = quedan
    progreso.guardar()


# ---------- 1. Roles, categorías y canales ----------

async def copiar_roles(origen, destino, progreso):
    mapa = {origen.default_role.id: destino.default_role}
    await destino.default_role.edit(permissions=origen.default_role.permissions)
    for rol in reversed(origen.roles):  # de arriba abajo para conservar el orden
        if rol.is_default() or rol.managed:  # los roles de bots no se pueden crear
            continue
        nuevo = destino.get_role(progreso.datos["roles"].get(str(rol.id), 0))
        if nuevo is None:
            nuevo = await destino.create_role(
                name=rol.name, permissions=rol.permissions, colour=rol.colour,
                hoist=rol.hoist, mentionable=rol.mentionable)
            progreso.datos["roles"][str(rol.id)] = nuevo.id
            progreso.guardar()
        mapa[rol.id] = nuevo
    return mapa


async def crear_canal(destino, canal, categoria, mapa_roles):
    permisos = {mapa_roles[t.id]: p for t, p in canal.overwrites.items() if t.id in mapa_roles}
    datos = {"name": canal.name, "overwrites": permisos}
    if isinstance(canal, discord.CategoryChannel):
        return await destino.create_category(**datos)
    datos["category"] = categoria
    if isinstance(canal, discord.TextChannel):
        return await destino.create_text_channel(
            **datos, topic=canal.topic or "", nsfw=canal.nsfw,
            slowmode_delay=canal.slowmode_delay)
    if isinstance(canal, discord.ForumChannel):
        try:
            return await destino.create_forum(**datos, topic=canal.topic or "", nsfw=canal.nsfw)
        except discord.HTTPException:  # el destino no tiene "Comunidad" activada
            return await destino.create_text_channel(**datos)
    if isinstance(canal, discord.StageChannel):
        try:
            return await destino.create_stage_channel(**datos)
        except discord.HTTPException:
            return await destino.create_voice_channel(**datos)
    return await destino.create_voice_channel(
        **datos, user_limit=canal.user_limit,
        bitrate=min(canal.bitrate, int(destino.bitrate_limit)))


async def copiar_estructura(origen, destino, progreso, mapa_roles):
    """Crea categorías y canales.

    Devuelve (original, copia, carpeta de respaldo) y los nombres que no cupieron.
    """
    sin_sitio = []

    async def asegurar(canal, categoria=None):
        clave = str(canal.id)
        nuevo = await buscar(destino, progreso.datos["canales"].get(clave))
        if nuevo is None:
            if sin_sitio:  # ya se llenó: no seguir intentando
                sin_sitio.append(canal.name)
                return None
            try:
                nuevo = await crear_canal(destino, canal, categoria, mapa_roles)
            except discord.HTTPException as e:
                if e.code != 30013:  # 30013 = el servidor ya tiene 500 canales
                    raise
                sin_sitio.append(canal.name)
                return None
            progreso.datos["canales"][clave] = nuevo.id
            progreso.datos["ultimo"].pop(clave, None)
            progreso.guardar()
        return nuevo

    raiz = BASE / "respaldo" / limpiar(origen.name)
    grupos = []
    for n, (categoria, canales) in enumerate(origen.by_category(), 1):
        nueva_categoria = await asegurar(categoria) if categoria else None  # en orden
        carpeta = raiz / f"{n:02d} - {limpiar(categoria.name if categoria else 'Sin categoría')}"
        grupos.append((canales, nueva_categoria, carpeta))

    turnos = asyncio.Semaphore(CREAR_A_LA_VEZ)

    async def llenar(canales, categoria, carpeta):
        """Dentro de una categoría se crea en orden; varias categorías van a la vez."""
        hechos = []
        async with turnos:
            for m, canal in enumerate(canales, 1):
                nuevo = await asegurar(canal, categoria)
                if nuevo is not None:
                    hechos.append((canal, nuevo, carpeta / f"{m:02d} - {limpiar(canal.name)}"))
        return hechos

    resultados = await asyncio.gather(*(llenar(*g) for g in grupos), return_exceptions=True)
    for error in resultados:
        if isinstance(error, Exception):
            raise error
    return [par for hechos in resultados for par in hechos], sin_sitio


# ---------- 2. Mensajes y archivos ----------

async def subir(nuevo, texto, lote, embeds):
    """Envía un mensaje. Si Discord responde que pesa demasiado, prueba los archivos
    de uno en uno y los que no pasen se guardan en "pesados", sin avisar en el canal."""
    if not (texto or lote or embeds):
        return  # no queda nada que enviar
    try:
        await nuevo.send(texto or None, embeds=embeds, allowed_mentions=SIN_PINGS,
                         files=[discord.File(ruta, filename=nombre) for ruta, nombre, _ in lote])
    except discord.HTTPException as e:
        if e.status != 413 or not lote:  # 413 = demasiado pesado
            raise
        if len(lote) > 1:  # puede que solo no quepan todos juntos
            await subir(nuevo, texto, lote[:1], embeds)
            for archivo in lote[1:]:
                await subir(nuevo, None, [archivo], [])
        else:
            ruta, _, pesado = lote[0]
            pesado.parent.mkdir(parents=True, exist_ok=True)
            ruta.replace(pesado)
            await subir(nuevo, texto, [], embeds)  # el texto sí se copia


async def copiar_mensajes(canal, nuevo, carpeta, progreso):
    carpeta.mkdir(parents=True, exist_ok=True)
    clave = str(canal.id)
    ultimo = progreso.datos["ultimo"].get(clave)
    desde = discord.Object(id=ultimo) if ultimo else None
    limite = nuevo.guild.filesize_limit
    respaldo = BASE / "respaldo"
    servidor, *subcarpetas = carpeta.relative_to(respaldo).parts
    pesados = respaldo / servidor / "pesados" / Path(*subcarpetas)
    saltar = (discord.MessageType.thread_starter_message, discord.MessageType.poll_result)
    if not ultimo:  # canal desde cero: registro nuevo, sin líneas repetidas
        (carpeta / "mensajes.txt").unlink(missing_ok=True)

    async for msg in canal.history(limit=None, after=desde, oldest_first=True):
        if (msg.author == bot.user or msg.content.startswith(("!copiar", "!continuar"))
                or msg.content == "BORRAR TODO" or msg.is_system() or msg.type in saltar):
            continue

        fecha = msg.created_at.astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        reenviados = msg.message_snapshots
        contenido = "\n".join([msg.content] + [f"↪ Reenviado: {r.content}" for r in reenviados])
        contenido += "".join(f"\n[sticker: {s.name}]" for s in msg.stickers)
        contenido = contenido.strip()
        adjuntos = list(msg.attachments) + [a for r in reenviados for a in r.attachments]

        # a) Guardar en el disco (a la vez); lo que no cabe va directo a "pesados"
        async def bajar(adjunto):
            nombre = Path(limpiar_archivo(adjunto.filename))
            corto = str(adjunto.id)[-4:]  # para que dos "video.mp4" no se pisen
            pesado = pesados / f"{nombre.stem}_{corto}{nombre.suffix}"
            ruta = pesado if adjunto.size > limite else carpeta / f"{fecha}_{corto}_{nombre}"
            try:
                ruta.parent.mkdir(parents=True, exist_ok=True)
                await adjunto.save(ruta)
                return ruta, adjunto.filename, adjunto.size, pesado
            except (discord.HTTPException, OSError) as e:
                progreso.fallo(f"#{canal.name} {fecha}: no se descargó {adjunto.filename} ({e})")

        descargados = [d for d in await asyncio.gather(*map(bajar, adjuntos)) if d]

        # b) Repartir los archivos en mensajes que Discord acepte
        lotes, peso = [[]], 0
        for ruta, nombre, tam, pesado in descargados:
            if ruta == pesado:
                continue
            if lotes[-1] and (len(lotes[-1]) == 10 or peso + tam > MAX_POR_MENSAJE):
                lotes.append([])
                peso = 0
            lotes[-1].append((ruta, nombre, pesado))
            peso += tam

        # c) Subir al servidor nuevo, sin el nombre, la fecha ni la hora originales
        ids = {**progreso.datos["roles"], **progreso.datos["canales"]}
        texto = re.sub(r"<(#|@&)(\d+)>", lambda m: f"<{m[1]}{ids.get(m[2], m[2])}>", contenido)
        partes = [texto[i:i + 2000] for i in range(0, len(texto), 2000)] or [""]
        embeds = [e for e in msg.embeds if e.type == "rich"]

        try:
            for parte in partes[:-1]:
                await nuevo.send(parte, allowed_mentions=SIN_PINGS)
            await subir(nuevo, partes[-1], lotes[0], embeds)
            for lote in lotes[1:]:
                await subir(nuevo, None, lote, [])
        except discord.HTTPException as e:
            progreso.fallo(f"#{canal.name} {fecha}: no se pudo subir ({e})")

        # d) Anotar en el respaldo dónde quedó cada archivo
        with open(carpeta / "mensajes.txt", "a", encoding="utf-8") as registro:
            registro.write(f"[{fecha}] {msg.author}: {contenido}\n")
            for ruta, _, _, pesado in descargados:
                if ruta == pesado or not ruta.exists():
                    registro.write(f"    archivo pesado: {pesado.relative_to(respaldo).as_posix()}\n")
                else:
                    registro.write(f"    archivo: {ruta.name}\n")

        progreso.datos["ultimo"][clave] = msg.id
        progreso.guardar()


# ---------- 3. Hilos, publicaciones de foro y emojis ----------

async def copiar_hilos(canal, padre, carpeta, progreso, turnos):
    hilos = {h.id: h for h in canal.threads}
    async for h in canal.archived_threads(limit=None):
        hilos[h.id] = h
    if isinstance(canal, discord.TextChannel) and not canal.is_news():
        async for h in canal.archived_threads(limit=None, private=True):
            hilos[h.id] = h

    async def copiar_uno(hilo, nuevo, destino_carpeta):
        async with turnos:
            await copiar_mensajes(hilo, nuevo, destino_carpeta, progreso)

    listos = []
    for hilo in sorted(hilos.values(), key=lambda h: h.id):  # del más antiguo al más nuevo
        clave = str(hilo.id)
        nuevo = await buscar(padre.guild, progreso.datos["canales"].get(clave))
        if nuevo is None:
            try:
                if isinstance(padre, discord.ForumChannel):
                    nuevo = (await padre.create_thread(
                        name=hilo.name, content=f"📌 {hilo.name}",
                        allowed_mentions=SIN_PINGS)).thread
                else:
                    tipo = (discord.ChannelType.private_thread if hilo.is_private()
                            else discord.ChannelType.public_thread)
                    nuevo = await padre.create_thread(name=hilo.name, type=tipo)
            except discord.HTTPException as e:  # que no frene a los demás hilos
                progreso.fallo(f"#{canal.name}: no se creó el hilo {hilo.name} ({e})")
                continue
            progreso.datos["canales"][clave] = nuevo.id
            progreso.datos["ultimo"].pop(clave, None)
            progreso.guardar()
        listos.append((hilo, nuevo, carpeta / "hilos" / f"{limpiar(hilo.name)}_{clave[-4:]}"))

    resultados = await asyncio.gather(*(copiar_uno(*h) for h in listos), return_exceptions=True)
    for error in resultados:
        if isinstance(error, Exception):
            raise error


async def copiar_emojis(origen, destino, progreso):
    existentes = {e.name for e in destino.emojis}
    for emoji in origen.emojis:
        if emoji.name in existentes:
            continue
        try:
            await destino.create_custom_emoji(name=emoji.name, image=await emoji.read())
        except discord.HTTPException as e:
            progreso.fallo(f"Emoji {emoji.name}: {e}")


# ---------- 4. Enviar fotos, videos y archivos a un canal ----------

async def subir_tanda(canal, archivos):
    """Sube hasta 10 archivos en un mensaje. Si Discord lo rechaza, prueba uno por uno.

    Cada archivo va con sus bytes originales y con su nombre y extensión, así un video
    sigue siendo un video. Devuelve (cuántos se enviaron, lo que no se pudo enviar).
    """
    try:
        await canal.send(files=[discord.File(io.BytesIO(datos), filename=nombre)
                                for nombre, datos in archivos],
                         allowed_mentions=SIN_PINGS)
        return len(archivos), []
    except discord.HTTPException as e:
        if len(archivos) == 1:
            return 0, [f"{archivos[0][0]} (Discord lo rechazó, código {e.status})"]
        enviados, fallos = 0, []
        for archivo in archivos:  # uno que pese demasiado no debe tumbar a los demás
            ok, malos = await subir_tanda(canal, [archivo])
            enviados += ok
            fallos += malos
        return enviados, fallos


def contenido_y_adjuntos(mensaje, incluir_contenido=True):
    """Obtiene texto y archivos de un mensaje normal o de uno reenviado en Discord.

    Los audios y notas de voz se tratan como cualquier adjunto: se conserva su
    nombre y extensión original, por lo que Discord puede reconocer el formato.
    """
    partes = []
    texto = (getattr(mensaje, "content", "") or "").strip() if incluir_contenido else ""
    if texto:
        partes.append(texto)

    adjuntos = []
    embeds = []
    vistos = set()

    def agregar(lista):
        for adjunto in lista or ():
            identificador = getattr(adjunto, "id", None) or getattr(adjunto, "url", None)
            if identificador not in vistos:
                vistos.add(identificador)
                adjuntos.append(adjunto)

    agregar(getattr(mensaje, "attachments", ()))
    for reenviado in getattr(mensaje, "message_snapshots", ()) or ():
        texto_reenviado = (getattr(reenviado, "content", "") or "").strip()
        if texto_reenviado:
            partes.append(f"↪ **Reenviado:**\n{texto_reenviado}")
        agregar(getattr(reenviado, "attachments", ()))
        embeds.extend(e for e in (getattr(reenviado, "embeds", ()) or ())
                      if getattr(e, "type", None) == "rich")
        for sticker in getattr(reenviado, "stickers", ()) or ():
            partes.append(f"[sticker reenviado: {sticker.name}]")

    for sticker in getattr(mensaje, "stickers", ()) or ():
        partes.append(f"[sticker: {sticker.name}]")

    return "\n\n".join(partes), adjuntos, embeds


async def enviar_multimedia(canal, adjuntos, texto="", embeds=None):
    """Envía texto, archivos, audios y vistas enriquecidas de mensajes reenviados.

    Un archivo que pesa demasiado o que falla no detiene a los demás. Conserva el
    nombre y la extensión de cada archivo, y devuelve (enviados, fallos).
    """
    limite = canal.guild.filesize_limit
    enviados, fallos = 0, []

    try:  # si el mensaje traía texto, va primero (Discord corta cada parte en 2000 caracteres)
        for i in range(0, len(texto), 2000):
            await canal.send(texto[i:i + 2000], allowed_mentions=SIN_PINGS)
    except discord.HTTPException as e:
        fallos.append(f"el texto no se pudo enviar ({e.status})")

    for inicio in range(0, len(embeds or []), 10):
        try:
            await canal.send(embeds=embeds[inicio:inicio + 10], allowed_mentions=SIN_PINGS)
        except discord.HTTPException as e:
            fallos.append(f"un contenido enriquecido reenviado no se pudo enviar ({e.status})")

    tandas, peso = [], 0
    for adjunto in adjuntos:
        if adjunto.size > limite:  # ni se descarga: Discord lo iba a rechazar
            fallos.append(f"{adjunto.filename} pesa {adjunto.size / 1_048_576:.1f} MB y el "
                          f"límite de ese servidor es {limite / 1_048_576:.0f} MB")
            continue
        if not tandas or len(tandas[-1]) == MAX_ARCHIVOS or peso + adjunto.size > MAX_POR_MENSAJE:
            tandas.append([])
            peso = 0
        tandas[-1].append(adjunto)
        peso += adjunto.size

    for tanda in tandas:
        bajados = []
        for adjunto in tanda:
            try:
                bajados.append((adjunto.filename, await adjunto.read()))
            except discord.HTTPException as e:
                fallos.append(f"{adjunto.filename} no se pudo bajar de Discord ({e.status})")
        if bajados:
            ok, malos = await subir_tanda(canal, bajados)
            enviados += ok
            fallos += malos
    return enviados, fallos


def resumen_envio(canal, enviados, fallos):
    texto = f"✅ Contenido enviado a #{canal.name}. Archivos enviados: {enviados}."
    if fallos:
        texto += "\n❌ No se pudieron enviar:\n" + "\n".join(f"• {f}" for f in fallos)
    return texto[:1990]


@bot.command()
@commands.guild_only()
async def enviar(ctx, id_canal: str = None):
    """Manda archivos, audios y mensajes reenviados a un canal."""
    if id_canal is None:
        await ctx.send("📎 Escribe el **ID del canal** donde quieres enviar (tienes 60 segundos).")
        try:
            respuesta = await bot.wait_for(
                "message", timeout=60,
                check=lambda m: m.author == ctx.author and m.channel == ctx.channel)
        except asyncio.TimeoutError:
            return await ctx.send("⌛ Se acabó el tiempo. Cancelado.")
        id_canal = respuesta.content
    limpio = id_canal.strip(" <#>")  # también sirve si pegas una mención del canal
    if not limpio.isdigit():
        return await ctx.send("❌ Eso no es un ID de canal (son solo números).")

    canal = bot.get_channel(int(limpio))
    servidor = getattr(canal, "guild", None)
    if servidor is None or not isinstance(canal, discord.abc.Messageable):
        return await ctx.send("❌ No encuentro ese canal. Revisa el ID o invítame a su servidor.")
    if not await es_admin(servidor, ctx.author):
        return await ctx.send("❌ Necesitas permiso de Administrador en ese servidor.")
    permisos = canal.permissions_for(servidor.me)
    if not (permisos.send_messages and permisos.attach_files):
        return await ctx.send(f"❌ No puedo enviar archivos en #{canal.name}. Dame permiso para "
                              "enviar mensajes y adjuntar archivos ahí.")

    total = 0
    if ctx.message.attachments or getattr(ctx.message, "message_snapshots", None):
        # También permite adjuntar o reenviar contenido junto al propio comando.
        # No se reenvía el texto del comando (!enviar ID_CANAL), solo los reenvíos adjuntos.
        texto, adjuntos, embeds = contenido_y_adjuntos(ctx.message, incluir_contenido=False)
        enviados, fallos = await enviar_multimedia(canal, adjuntos, texto, embeds)
        total += enviados
        await ctx.send(resumen_envio(canal, enviados, fallos))

    cola = asyncio.Queue()  # lo que mandes mientras se sube algo queda aquí esperando

    async def recibir(mensaje):
        if mensaje.author == ctx.author and mensaje.channel == ctx.channel:
            cola.put_nowait(mensaje)

    await ctx.send(f"📎 Listo para **#{canal.name}** ({servidor.name}). Mándame fotos, videos, "
                   f"audios o mensajes reenviados; hasta {MAX_ARCHIVOS} archivos por mensaje. "
                   "Escribe `listo` para terminar.")
    bot.add_listener(recibir, "on_message")
    try:
        while True:
            try:
                msg = await asyncio.wait_for(cola.get(), timeout=300)
            except asyncio.TimeoutError:
                await ctx.send("⌛ Sin mensajes por 5 minutos. Cerré la sesión.")
                break
            texto_simple = msg.content.strip()
            tiene_reenvios = bool(getattr(msg, "message_snapshots", None))
            if not msg.attachments and not tiene_reenvios:
                if texto_simple.lower() in ("listo", "cancelar"):
                    break
                await ctx.send("Mándame archivos, audios o un mensaje reenviado; escribe `listo` para terminar.")
                continue
            texto, adjuntos, embeds = contenido_y_adjuntos(msg)
            enviados, fallos = await enviar_multimedia(canal, adjuntos, texto, embeds)
            total += enviados
            await ctx.send(resumen_envio(canal, enviados, fallos))
    finally:
        bot.remove_listener(recibir, "on_message")
    await ctx.send(f"🏁 Sesión cerrada. Archivos enviados en total: {total}.")


@bot.command()
@commands.guild_only()
async def enviarmsg(ctx, id_canal: str, *, mensaje: str):
    """Envía texto a un canal: !enviarmsg ID_CANAL mensaje que quieras enviar."""
    limpio = id_canal.strip(" <#>")
    if not limpio.isdigit():
        return await ctx.send("❌ Eso no es un ID de canal (son solo números).")

    canal = bot.get_channel(int(limpio))
    servidor = getattr(canal, "guild", None)
    if servidor is None or not isinstance(canal, discord.abc.Messageable):
        return await ctx.send("❌ No encuentro ese canal. Revisa el ID o invita al bot a su servidor.")
    if not await es_admin(servidor, ctx.author):
        return await ctx.send("❌ Necesitas permiso de Administrador en ese servidor.")

    permisos = canal.permissions_for(servidor.me)
    if not permisos.send_messages:
        return await ctx.send(f"❌ No puedo enviar mensajes en #{canal.name}.")

    mensaje = mensaje.strip()
    if not mensaje:
        return await ctx.send("❌ Escribe el texto después del ID. Ejemplo: `!enviarmsg 123456789 Hola`.")

    try:
        for inicio in range(0, len(mensaje), 2000):
            await canal.send(mensaje[inicio:inicio + 2000], allowed_mentions=SIN_PINGS)
    except discord.HTTPException as e:
        return await ctx.send(f"❌ Discord no pudo enviar el mensaje (código {e.status}).")

    await ctx.send(f"✅ Mensaje enviado a #{canal.name} ({servidor.name}).")


# ---------- Comandos ----------

async def avisar(estado, texto):
    """El estado es solo informativo: si Discord no deja editarlo, la copia sigue."""
    try:
        await estado.edit(content=texto)
    except Exception:
        pass


async def copiar_contenido(pares, estado, progreso):
    """Copia varios canales e hilos a la vez. Dentro de cada uno los mensajes van en orden."""
    turnos = asyncio.Semaphore(COPIAR_A_LA_VEZ)
    hechos, avisado = 0, 0.0

    async def uno(n, canal, nuevo, carpeta):
        nonlocal hechos, avisado
        try:
            async with turnos:
                print(f"[{n}/{len(pares)}] {canal.name}")
                if isinstance(canal, discord.abc.Messageable):
                    await copiar_mensajes(canal, nuevo, carpeta, progreso)
            # fuera del turno: cada hilo pide el suyo
            if isinstance(canal, (discord.TextChannel, discord.ForumChannel)):
                await copiar_hilos(canal, nuevo, carpeta, progreso, turnos)
        except Exception as e:  # un canal con problemas no detiene los demás
            traceback.print_exc()
            progreso.fallo(f"#{canal.name}: {type(e).__name__}: {e}")
        hechos += 1
        if time.monotonic() - avisado > 5:  # editar muy seguido también frena
            avisado = time.monotonic()
            await avisar(estado, f"⏳ Canales copiados: {hechos}/{len(pares)}")

    await asyncio.gather(*(uno(n, *par) for n, par in enumerate(pares, 1)))


async def es_admin(servidor, usuario):
    """Si tiene Administrador en ese servidor (el dueño siempre lo tiene)."""
    try:
        miembro = await servidor.fetch_member(usuario.id)
    except discord.NotFound:  # no está en el servidor
        return False
    return miembro.guild_permissions.administrator

async def ejecutar(ctx, id_destino, desde_cero):
    origen, destino = ctx.guild, bot.get_guild(id_destino)
    if destino is None:
        return await ctx.send("❌ No estoy en ese servidor. Revisa el ID o invítame allí.")
    if destino == origen:
        return await ctx.send("❌ El origen y el destino no pueden ser el mismo.")
    if not (await es_admin(origen, ctx.author) and await es_admin(destino, ctx.author)):
        return await ctx.send("❌ Necesitas permiso de Administrador en los DOS servidores.")
    if not (origen.me.guild_permissions.administrator
            and destino.me.guild_permissions.administrator):
        return await ctx.send("❌ Necesito permiso de Administrador en los dos servidores.")
    if candado.locked():
        return await ctx.send("⏳ Ya hay una copia en curso.")

    async with candado:
        progreso = Progreso(origen.id, destino.id)
        if not desde_cero and not progreso.ruta.exists():
            return await ctx.send("No hay una copia a medias. Usa `!copiar ID_DESTINO`.")
        if desde_cero and not await confirmar_borrado(ctx, origen, destino):
            return await ctx.send("Cancelado. No se borró nada.")

        estado = await ctx.send("⏳ Preparando...")
        try:
            if desde_cero:  # se guarda ANTES de borrar, para poder continuar
                # destino.channels omite los tipos que discord.py no conoce (p. ej. el 20)
                ids = [c.id for c in destino.channels]
                progreso.datos.update(canales={}, ultimo={}, protegidos=[], por_borrar=ids)
                progreso.guardar()
            if progreso.datos.get("por_borrar"):
                await avisar(estado, "⏳ Borrando los canales del destino...")
                await borrar_canales(destino, progreso)
            await avisar(estado, "⏳ Copiando roles y canales...")
            mapa_roles = await copiar_roles(origen, destino, progreso)
            pares, sin_sitio = await copiar_estructura(origen, destino, progreso, mapa_roles)
            await borrar_protegidos(origen, destino, progreso)
            if sin_sitio:  # borrar los viejos de Comunidad pudo dejar huecos: reintentar
                pares, sin_sitio = await copiar_estructura(origen, destino, progreso, mapa_roles)
            if sin_sitio:
                progreso.fallo(f"No cupieron (máximo 500): {', '.join(sin_sitio)}")
                copias = set(progreso.datos["canales"].values())
                ajenos = [c.name for c in destino.channels if c.id not in copias]
                if ajenos:
                    progreso.fallo("Ocupan sitio en el destino sin ser de la copia: "
                                   + ", ".join(ajenos))
            await avisar(estado, f"⏳ Copiando mensajes de {len(pares)} canales...")
            await copiar_contenido(pares, estado, progreso)
            await avisar(estado, "⏳ Copiando emojis...")
            await copiar_emojis(origen, destino, progreso)
        except Exception as e:
            traceback.print_exc()
            progreso.fallo(traceback.format_exc())
            return await ctx.send(
                f"❌ La copia se detuvo ({type(e).__name__}, detalle en errores.txt). Escribe "
                f"`!continuar {destino.id}` para seguir sin borrar lo copiado.")
        aviso = " (revisa errores.txt)" if progreso.fallos else ""
        if sin_sitio:
            aviso += (f"\n⚠️ Canales o categorías que no cupieron: {len(sin_sitio)}. El origen tiene "
                      f"{len(origen.channels)} y Discord permite 500 por servidor.")
        await ctx.send(f"✅ Copia terminada. Errores: {progreso.fallos}{aviso}")


@bot.command()
@commands.guild_only()
async def copiar(ctx, id_destino: int):
    await ejecutar(ctx, id_destino, desde_cero=True)


@bot.command()
@commands.guild_only()
async def continuar(ctx, id_destino: int):
    await ejecutar(ctx, id_destino, desde_cero=False)


@bot.command()
@commands.guild_only()
async def contar(ctx, id_destino: int):
    """Solo lee: qué hay de verdad en cada servidor y quién creó canales."""
    origen, destino = ctx.guild, bot.get_guild(id_destino)
    if destino is None:
        return await ctx.send("❌ No estoy en ese servidor.")
    if not (await es_admin(origen, ctx.author) and await es_admin(destino, ctx.author)):
        return await ctx.send("❌ Necesitas permiso de Administrador en los DOS servidores.")

    # La API devuelve TODOS los canales, también los tipos que discord.py no muestra
    en_origen = await bot.http.get_all_guild_channels(origen.id)
    en_destino = await bot.http.get_all_guild_channels(destino.id)
    copias = set(Progreso(origen.id, destino.id).datos["canales"].values())
    ajenos = [c for c in en_destino if int(c["id"]) not in copias]
    tipos = Counter(TIPOS.get(c["type"], f"tipo {c['type']}") for c in ajenos)
    nombres = {c["name"] for c in en_origen}
    de_mas = Counter(c["name"] for c in en_destino) - Counter(c["name"] for c in en_origen)
    repetidos = sum(n for nombre, n in de_mas.items() if nombre in nombres)

    creadores = Counter()
    try:
        async for entrada in destino.audit_logs(
                limit=None, after=discord.utils.utcnow() - timedelta(days=1),
                action=discord.AuditLogAction.channel_create):
            creadores[str(entrada.user)] += 1
    except discord.HTTPException as e:
        creadores[f"no pude leer el registro de auditoría, error {e.status}"] += 0

    resumen = "\n".join([
        "**Según Discord ahora mismo** (cuentan las categorías, no los hilos)",
        f"• Origen {origen.name}: {len(en_origen)}",
        f"• Destino {destino.name}: {len(en_destino)}",
        f"• De la copia: {len(en_destino) - len(ajenos)}",
        f"• Que NO son de la copia: {len(ajenos)} "
        f"({', '.join(f'{t}: {n}' for t, n in tipos.most_common()) or 'ninguno'})",
        f"• Repetidos de más: {repetidos}",
        "**Canales creados en el destino en las últimas 24 h** (incluye ya borrados)",
        *(f"• {quien}: {n}" for quien, n in creadores.most_common(8)),
    ])
    detalle = [resumen, "", "Canales del destino, del más antiguo al más nuevo:"]
    for c in sorted(en_destino, key=lambda c: int(c["id"])):
        creado = discord.utils.snowflake_time(int(c["id"])).astimezone()
        clase = "copia" if int(c["id"]) in copias else "AJENO"
        detalle.append(f"{creado:%Y-%m-%d %H:%M:%S}  {clase}  "
                       f"{TIPOS.get(c['type'], c['type'])}  {c['name']}  ({c['id']})")
    (BASE / "diagnostico.txt").write_text("\n".join(detalle), encoding="utf-8")
    print(resumen)
    await ctx.send(resumen[:1900] + "\nDetalle en `diagnostico.txt`.", allowed_mentions=SIN_PINGS)


@copiar.error
@continuar.error
@contar.error
async def error_comando(ctx, error):
    if isinstance(error, commands.UserInputError):
        await ctx.send(f"Uso: `!{ctx.command.name} ID_DEL_SERVIDOR_DESTINO`")
    else:
        traceback.print_exception(type(error), error, error.__traceback__)


@bot.event
async def on_ready():
    origen = bot.get_guild(GUILD_ID)
    if origen is None:
        print(
            f"ERROR: el bot no está en el servidor configurado como origen "
            f"(GUILD_ID={GUILD_ID}). Invítalo a ese servidor y revisa el ID."
        )
    else:
        print(
            f"Conectado como {bot.user}. Servidor de origen: {origen.name} "
            f"({origen.id}). Escribe allí: !copiar ID_DESTINO"
        )


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Falta la variable de entorno DISCORD_TOKEN.")
    bot.run(token)
