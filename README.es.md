# Currency bot

[English](README.md) · [Русский](README.ru.md) · [Español](README.es.md)

Un bot de Telegram que envía los tipos de cambio oficiales del **dólar (USD),
el euro (EUR), la libra esterlina (GBP),
el franco suizo (CHF) y el yuan (CNY)** frente al rublo cada día a las **5:00 de la
mañana en la zona horaria local de cada usuario**. Los tipos de cambio
provienen del **Banco de Rusia** (a través del feed JSON gratuito
[cbr-xml-daily.ru](https://www.cbr-xml-daily.ru/)), se consultan una vez al día
y se guardan en caché. Los suscriptores se almacenan en SQLite, por lo que los
reinicios no pierden a nadie.

Los mensajes del bot están en ruso.

## Características

- Envío diario de USD/RUB, EUR/RUB, GBP/RUB, CHF/RUB y CNY/RUB a las 5:00 en la zona horaria de cada usuario
- Tipos de cambio oficiales del Banco de Rusia: una solicitud al día (05:00 MSK), con caché
- Selector de zona horaria con botones inline: todos los desplazamientos UTC
  presentes en la base IANA, ordenados de forma ascendente, con paginación;
  también se puede escribir el nombre IANA de la zona (p. ej., `Asia/Yekaterinburg`)
- Teclado de respuesta con «Изменить часовой пояс» (cambiar la zona horaria)
- Una tarea programada por zona horaria: escala bien con muchos usuarios
- Como máximo un resumen por usuario y día local: cambiar de zona horaria
  a mitad del día nunca provoca un segundo mensaje
- Almacenamiento en SQLite (asíncrono con `aiosqlite`): los suscriptores sobreviven a los reinicios
- Copias de seguridad automáticas de la base de datos a las 03:00 MSK, con retención
- Respeta los límites de Telegram mediante un retardo configurable entre mensajes
- Gestiona usuarios que bloquean el bot, reintentos y `RetryAfter` automáticamente
- Registros rotativos (`bot.log`, 5 MB × 3) y salida estándar para `journald`
- Apagado ordenado: espera a los envíos en curso antes de cerrar la base de datos

## Cómo funciona

1. Una vez al día, a las **05:00 MSK**, el bot consulta los tipos oficiales de
   USD, EUR, GBP, CHF y CNY en el [feed del Banco de Rusia](https://www.cbr-xml-daily.ru/daily_json.js)
   y los guarda en caché para el resto del día.
2. El usuario elige su desplazamiento UTC con botones inline (o envía un
   nombre de zona IANA como `Europe/Moscow`). El bot asigna el desplazamiento
   a una zona representativa y guarda la suscripción en SQLite.
3. Se programa una tarea cron por **zona horaria** (no por usuario). A las
   5:00 hora local, esa tarea envía los tipos en caché a todos los usuarios
   de la zona.
4. A las 03:00 MSK, el bot crea una copia consistente de la base SQLite en `backups/`.

## Escalabilidad

Este bot está pensado para **audiencias pequeñas y medianas**: hasta unos
pocos miles de usuarios.

- **Feed del CBR**: 1 solicitud al día, gratuito y sin clave API.
- **Telegram**: ~30 mensajes por segundo. La constante `SEND_DELAY` reparte
  los envíos, de modo que incluso miles de usuarios en una misma zona se
  atienden de forma segura.
- **Mapa de zonas en memoria + SQLite**: suficiente para miles de usuarios.
  La lista de suscriptores se carga una vez al arrancar y se refleja en
  memoria para envíos rápidos; SQLite solo se usa como almacenamiento duradero.
- **Un solo proceso**: el bot mantiene las tareas programadas en memoria, por
  lo que ejecutar varias instancias duplicaría los envíos. Si algún día hace
  falta escalar más allá de un proceso, hay que mover el estado del
  planificador a un almacén compartido (p. ej., Redis + job store de `apscheduler`).

## Requisitos

- Python 3.10+
- Un token de bot de Telegram de [@BotFather](https://t.me/BotFather)

## Instalación

```bash
git clone https://github.com/wnselin/currencyBot.git
cd currencyBot

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Configuración

Crea un archivo `.env` en la raíz del proyecto:

```env
BOT_TOKEN=123456789:AAExampleTokenReplaceMe
```

Obtén el token de [@BotFather](https://t.me/BotFather) con `/newbot`.

Variables opcionales (los valores por defecto sirven para la mayoría de los casos):

| Variable | Valor por defecto | Descripción |
|---|---|---|
| `DB_PATH` | `<proyecto>/bot.db` | Ruta de la base de datos SQLite |
| `BACKUP_DIR` | `<proyecto>/backups` | Directorio de las copias de seguridad |
| `BACKUP_KEEP` | `7` | Número de copias recientes que se conservan |
| `LOG_PATH` | `<proyecto>/bot.log` | Ruta del archivo de registro |

## Ejecución

```bash
python main.py
```

## Ejecución como servicio systemd

Crea `/etc/systemd/system/tgbot.service`:

```ini
[Unit]
Description=tgbot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/currencybot
ExecStart=/opt/currencybot/venv/bin/python /opt/currencybot/main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Actívalo e inícialo:

```bash
systemctl daemon-reload
systemctl enable --now tgbot
systemctl status tgbot
```

Registros:

```bash
journalctl -u tgbot -f
```

## Comandos y botones del bot

| Comando / botón | Descripción |
|---|---|
| `/start` | Saludo, teclado y configuración de la zona horaria |
| 🕒 Изменить часовой пояс | Botones inline con desplazamientos UTC y paginación |

Cualquier mensaje de texto se interpreta como un nombre de zona horaria IANA
(`Europe/Moscow`, `Asia/Yekaterinburg`, etc.).

## Datos y copias de seguridad

- `bot.db`: base de datos SQLite con la lista de suscriptores
- `backups/`: copias con marca de tiempo (`bot_YYYYMMDD_HHMMSS.db.bak`),
  creadas con la API de copia en línea de SQLite para garantizar la consistencia
- `bot.log`, `bot.log.1`, …: registros rotativos de la aplicación

Nada de esto debe subirse a Git; consulta `.gitignore`.

## Sobre los límites de uso

- **Feed del CBR**: 1 solicitud al día → totalmente gratuito, sin clave API.
- **Telegram**: ~30 mensajes por segundo. `SEND_DELAY` mantiene los envíos
  dentro del límite incluso en zonas horarias con muchos usuarios.

## Licencia

MIT