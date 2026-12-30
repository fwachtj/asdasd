# Migrador de Discord en Vercel

Este proyecto ejecuta el bot como un **Vercel Daemon**. La carpeta `worker/` contiene el proceso Python y su Dockerfile; la raíz incluye una página estática mínima para que Vercel no intente tratar `bot.py` como una Vercel Function de Python.

## 1. Estructura

```text
.
├── index.html
├── vercel.json
├── README.md
└── worker/
    ├── Dockerfile
    ├── requirements.txt
    ├── bot.py
    └── .dockerignore
```

## 2. Variables de entorno

En **Vercel → Project → Settings → Environment Variables**, añade estas dos variables para **Production**:

| Variable | Valor |
|---|---|
| `DISCORD_TOKEN` | Token del bot, desde Discord Developer Portal → Bot |
| `GUILD_ID` | ID numérico del servidor de ORIGEN donde escribirás los comandos |

Después de cambiar variables, crea un nuevo despliegue de Production.

## 3. Configurar Discord

1. En Discord Developer Portal, abre tu aplicación → **Bot**.
2. Activa **Message Content Intent**.
3. Invita el bot al servidor de origen (el indicado en `GUILD_ID`) y al servidor de destino.
4. Para la migración completa, dale Administrador al bot en ambos servidores.
5. La persona que ejecute los comandos debe tener Administrador en ambos servidores.

## 4. Cómo funciona `GUILD_ID`

`GUILD_ID` fija el servidor de ORIGEN. El bot solo acepta comandos escritos en ese servidor. El servidor de DESTINO se indica en cada comando:

- `!copiar ID_DESTINO` — borra los canales/categorías del destino tras pedir confirmación y copia desde cero.
- `!continuar ID_DESTINO` — retoma una copia interrumpida.
- `!contar ID_DESTINO` — compara el estado de ambos servidores.
- `!enviar ID_CANAL` — envía archivos y mensajes reenviados al canal indicado.
- `!enviarmsg ID_CANAL texto...` — envía texto al canal indicado.

## 5. Configuración de Vercel

- **Root Directory:** raíz del repositorio (`./`).
- **Framework Preset:** `Other`.
- **Build Command:** vacío / predeterminado.
- **Output Directory:** vacío / predeterminado.
- Conserva `vercel.json` en la raíz y no muevas la carpeta `worker/` fuera del repositorio.

El `vercel.json` declara el Daemon `discord-migrador`, que construye `worker/Dockerfile` y ejecuta una instancia en `iad1`. Los Daemons solo arrancan cuando el despliegue se convierte en **Production**; los Preview Deployments no los ejecutan.

## 6. Respaldos

Los respaldos (`respaldo/`), archivos de progreso, `errores.txt` y `diagnostico.txt` se guardan dentro de `/app/state` en el contenedor. El almacenamiento local del Daemon es efímero: no lo consideres permanente y descarga los respaldos importantes a otro lugar.

## 7. Seguridad

`!copiar` puede borrar los canales y categorías del servidor de destino. Antes de escribir `BORRAR TODO`, confirma que el destino sea el correcto. No compartas `DISCORD_TOKEN` ni lo subas a GitHub.
