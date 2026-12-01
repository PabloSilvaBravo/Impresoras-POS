# Impresoras-POS

Servicio HTTP en una Raspberry Pi 5 para imprimir etiquetas en impresoras
térmicas **Xprinter XP-420B** (u otras compatibles con TSPL) vía API /
webhook. Preparado para crecer a varias impresoras USB conectadas a la misma
Pi.

Stack:

- Raspberry Pi OS Lite (64-bit), headless.
- Docker + Docker Compose.
- FastAPI + generador de comandos **TSPL** nativo de la XP-420B.
- Acceso directo al dispositivo USB (`/dev/usb/lpX`) — sin CUPS.

---

## 1. Flashear la Raspberry Pi desde tu Mac (sin pantalla)

1. Instala **Raspberry Pi Imager** en el Mac:
   `brew install --cask raspberry-pi-imager` (o descárgalo desde
   raspberrypi.com).
2. Inserta la microSD en el Mac.
3. Abre Raspberry Pi Imager y elige:
   - **Dispositivo:** Raspberry Pi 5
   - **Sistema:** Raspberry Pi OS **Lite (64-bit)**
   - **Almacenamiento:** tu microSD
4. Pulsa **"Siguiente" → "Editar ajustes"** y configura:
   - **Hostname:** `impresoras` (será `impresoras.local`).
   - **Usuario / contraseña:** por ejemplo `pi` y una contraseña fuerte.
   - **Wi-Fi:** SSID y contraseña de tu red (country: CL o el que
     corresponda). Si vas a usar Ethernet puedes saltarlo.
   - **Locale:** tu zona horaria y teclado.
   - **Pestaña Services:** habilita **SSH** (con contraseña, o mejor con
     clave pública si ya tienes una `~/.ssh/id_*.pub`).
5. Guarda, escribe la tarjeta y espera a que termine.
6. Inserta la microSD en la Pi, conecta la impresora XP-420B por USB, y
   alimenta la Pi. Espera ~1 minuto a que bootee y se conecte al Wi-Fi.

### Conectarte por SSH

Desde el Mac:

```bash
ssh pi@impresoras.local
```

Si `impresoras.local` no resuelve:

- Conéctala por cable Ethernet al router, o
- busca la IP en tu router / `arp -a`, y usa `ssh pi@<ip>`.

---

## 2. Instalar todo con un solo comando

Dentro de la Pi (por SSH):

```bash
curl -fsSL https://raw.githubusercontent.com/PabloSilvaBravo/Impresoras-POS/main/scripts/install.sh | bash
```

Este one-liner:

- Instala `git` si falta y clona el repo en `~/Impresoras-POS`.
- Lanza `scripts/bootstrap.sh`, que:
  - Hace `apt update` e instala `curl`, `gnupg`, `usbutils`, `openssl`.
  - Instala Docker Engine + Compose (oficial) y te agrega al grupo `docker`.
  - Carga el módulo del kernel `usblp` (crea `/dev/usb/lp0`, `/dev/usb/lp1`, …).
  - Instala la regla udev con permisos para impresoras USB.
  - Crea `.env` con un `API_TOKEN` aleatorio y `api/config/printers.yml`.
  - Hace `docker compose up -d --build` y espera a que `/health` responda.
  - Imprime al final la URL del servicio y el `API_TOKEN` generado.

> El bootstrap usa `sg docker -c ...` para tomar la membresía del grupo
> `docker` sin necesidad de cerrar sesión. Si prefieres, también puedes
> salir y volver a entrar por SSH después.

---

## 3. Configurar tus impresoras

Con el bootstrap ya corrido, el servicio levanta con la config por defecto
(una XP-420B en `/dev/usb/lp0`). Si tu layout es distinto:

1. Verifica qué ve la Pi:

   ```bash
   ~/Impresoras-POS/scripts/detect-printers.sh
   ```

2. Edita `~/Impresoras-POS/api/config/printers.yml` (ids, device, medidas).
   Para sumar más impresoras, duplica el bloque con otro `id` y `device`
   (`/dev/usb/lp1`, etc.) y reinicia: `docker compose restart api`.

3. Si no quieres autenticación (sólo LAN privada), edita `.env` y deja
   `API_TOKEN=` vacío. El token aleatorio generado por el bootstrap se
   imprimió al final de su ejecución y vive en `.env`.

### (Opcional) Nombres estables por impresora

Si vas a conectar varias XP-420B iguales, el orden de `lp0/lp1` puede
cambiar entre reinicios. Para fijarlos:

1. Conecta **sólo una** y corre `./scripts/detect-printers.sh`. Copia
   `idVendor`, `idProduct` y `serial`.
2. Edita `/etc/udev/rules.d/99-impresoras-pos.rules` (ya instalado por el
   bootstrap) y descomenta la línea `SYMLINK+="usb/xprinter-principal"`
   reemplazando los `XXXX/YYYY/ZZZZ`.
3. `sudo udevadm control --reload-rules && sudo udevadm trigger`.
4. En `printers.yml`, usa `device: /dev/usb/xprinter-principal`.

---

## 4. Operar el servicio

El bootstrap ya lo levantó. Para administrarlo:

```bash
cd ~/Impresoras-POS
docker compose ps
docker compose logs -f api
docker compose restart api
docker compose down      # detener
docker compose up -d     # iniciar
```

Desde tu Mac u otro equipo en la red:

```bash
curl http://impresoras.local:8000/health
```

---

## 5. Imprimir

### Prueba rápida

```bash
API_TOKEN=<tu token> ./scripts/test-print.sh principal http://impresoras.local:8000
```

### API

Todas las rutas aceptan `Authorization: Bearer <API_TOKEN>` si lo
configuraste.

- `GET /health` — estado del servicio.
- `GET /printers` — impresoras configuradas y si están conectadas.
- `GET /printers/discover` — lista los `/dev/usb/lpX` visibles.
- `POST /print/{printer_id}` — imprime una etiqueta estructurada.
- `POST /print/{printer_id}/raw` — envía comandos TSPL crudos (útil para
  diseños avanzados).
- `POST /document/{printer_id}` — baja un PDF (`pdf_url`) y lo imprime en una
  impresora IPP (la Brother A4), por su cola. Ver la sección 9.

Estructura de `POST /print/{printer_id}`:

```json
{
  "width_mm": 100,
  "height_mm": 60,
  "gap_mm": 2,
  "copies": 1,
  "elements": [
    {"type": "text",    "x_mm": 5,  "y_mm": 5,  "content": "Pedido #123", "font": "4"},
    {"type": "barcode", "x_mm": 5,  "y_mm": 20, "content": "POS-000123", "symbology": "128", "height_mm": 12},
    {"type": "qrcode",  "x_mm": 70, "y_mm": 20, "content": "https://tu-dominio/pedido/123", "cell_width": 4},
    {"type": "line",    "x_mm": 5,  "y_mm": 45, "width_mm": 90, "thickness_mm": 0.4},
    {"type": "box",     "x_mm": 5,  "y_mm": 50, "width_mm": 90, "height_mm": 5, "thickness": 2}
  ]
}
```

Tipos de elementos soportados: `text`, `barcode`, `qrcode`, `line`, `box`.
Coordenadas y medidas siempre en **milímetros** — el API convierte a
puntos según `dots_per_mm` de cada impresora (XP-420B = 8 dots/mm = 203 dpi).

### Webhook desde otro sistema

Apunta tu POS / ERP / Zapier / n8n a:

```
POST http://<ip-pi>:8000/print/principal
Authorization: Bearer <API_TOKEN>
Content-Type: application/json
```

con el mismo JSON de arriba.

---

## 6. Agregar más impresoras a futuro

1. Conecta la nueva impresora a un puerto USB libre.
2. `./scripts/detect-printers.sh` para ver el nuevo `/dev/usb/lpX` (o el
   symlink estable si configuraste udev).
3. Añade otro bloque en `api/config/printers.yml` con un `id` nuevo.
4. `docker compose restart api`.

No necesitas rebuildear la imagen Docker — el `/dev` del host está montado
y el contenedor ve los dispositivos nuevos al reiniciar el servicio.

---

## 7. Operación y mantenimiento

- Logs del servicio: `docker compose logs -f api`.
- Actualizar código: `git pull && docker compose up -d --build`.
- Autoarranque: Docker ya está configurado para iniciar al bootear; el
  servicio usa `restart: unless-stopped`.
- **Rotar el `API_TOKEN`** (si se filtró o por higiene):
  ```bash
  sed -i "s|^API_TOKEN=.*|API_TOKEN=$(openssl rand -hex 24)|" .env
  docker compose up -d --force-recreate api
  grep API_TOKEN .env
  ```
  Usa `up -d --force-recreate`, **no** `restart` — `restart` no relee el
  archivo `.env`.
- Acceso remoto seguro: si vas a exponer el puerto 8000 fuera de la LAN,
  ponlo detrás de un Cloudflare Tunnel o un reverse proxy con TLS
  (Caddy/Traefik) en vez de abrirlo directo a internet.

---

## 8. Troubleshooting

| Síntoma | Qué revisar |
|--------|-------------|
| `GET /printers` dice `available: false` | `ls /dev/usb/lp*` en la Pi. Si no aparece, revisa cable/USB y `sudo modprobe usblp`. |
| `curl` se queda colgado | La impresora está sin papel o apagada. |
| Imprime caracteres raros | Confirma que la XP-420B está en modo **TSPL** (no ESC/POS). Algunos modelos se cambian por software con la utilidad del fabricante en Windows. |
| Cambió `lp0` ↔ `lp1` tras reiniciar | Usa el symlink udev estable descrito en la sección 3. |
| Permiso denegado al escribir al device | Revisa que el bootstrap haya instalado `/etc/udev/rules.d/99-impresoras-pos.rules` y reinicia. |

---

## 9. Documentos A4 por IPP: la cola de `POST /document/{id}`

Desde el 1-dic-2026 cada impresora IPP (hoy la Brother DCP-T720DW) tiene su
cola en la Pi (`api/app/cola_ipp.py`), con el contrato v2 acordado con el
dashboard ese mismo día:

- Un documento a la vez, en orden de llegada. Nunca rechaza por estar ocupada:
  el documento espera su turno.
- Lo manda una tarea aparte de la petición. Si quien pidió cuelga (Cloudflare
  corta a los 100 s), el documento sale igual, completo. El turno se suelta
  recién cuando la impresora aceptó la última hoja.
- El PDF se baja (y con `ipp_format` fijo se convierte) apenas llega la
  petición, mientras espera su turno. Topes: la bajada entera 30 s, cada
  `pdfinfo` y `pdftoppm` 60 s (se mata el proceso), y el turno espera la
  preparación hasta 90 s. Si no alcanza, responde `bajada_fallida` o
  `conversion_fallida` sin haber mandado nada y pasa al siguiente: la cola
  nunca queda detenida por un documento.
- Antes de cada trabajo (cada hoja, en JPEG) consulta el estado de la
  impresora (Get-Printer-Attributes) y espera, sin mandarle nada, mientras
  imprime otra cosa (`processing`: lo que manda Simón desde su computador, o la
  hoja anterior del mismo documento) o está detenida (`stopped`: sin papel,
  atasco, tapa abierta u otra razón). Consulta cada 1,5 s, hasta
  `espera_impresora_max_s` (60 s). La Brother contesta esa consulta mientras
  imprime (medido el 1-dic-2026). Desde la hoja 2 de un documento con copias,
  ese tope sube 15 s por cada copia de más (`espera_impresora_max_s +
  (copies - 1) × 15`): la Brother imprime todas las copias de la hoja anterior
  antes de quedar libre, unos 9 s cada una.
- Esa espera larga es solo para una Brother que contesta que está ocupada o
  detenida. Apagada o sin red no contesta: antes de la primera hoja, a la
  tercera consulta seguida sin respuesta (no conecta, o conecta y no contesta)
  responde `impresora_no_responde` sin haber mandado nada. Tras una consulta
  sin respuesta la siguiente parte 2,5 s después de que partió esa, y cada una
  espera hasta 3 s la conexión: con la conexión rechazada responde a los 5 s,
  con la Brother apagada (la red tarda unos 3 s en decir que no está) a los
  9 s. Basta una respuesta entre medio para que la cuenta parta de nuevo.
  Desde la hoja 2 no se corta así: la primera hoja ya está en la bandeja y se
  espera hasta el tope, como con la Brother ocupada.
- Lo que la consulta no cubre: entre la respuesta `idle` y el Print-Job pasan
  décimas de segundo. Si justo en ese rato llega algo de otro computador, la
  Brother lo toma primero y retiene la respuesta a la hoja de la Pi hasta
  terminarlo (no contesta ocupada). La hoja sale después de eso; en JPEG eso
  queda entre dos hojas del documento, y si dura más que `ipp_timeout_s`
  (120 s) la hoja queda `sin_respuesta` aunque después salga. IPP no tiene
  cómo reservar la Brother, así que la Pi no puede cerrar esa ventana; solo
  `image/pwg-raster` evita que algo se meta entre las hojas de un documento.
- Plazo del pedido (`espera_max_s`, opcional): si el documento no alcanzó a
  mandar su primera hoja dentro de ese plazo, contado desde que llegó (por la
  cola, por la preparación o por la impresora ocupada o detenida), no se manda
  nada y responde `ocupada_agotada` con `resultado_desconocido: false`. Si vence
  mientras espera en la cola, responde en ese momento y sale de la cola. Una vez
  que salió la primera hoja el plazo ya se cumplió y el documento sigue hasta el
  final: cortarlo dejaría medio documento en la bandeja.
- Una hoja se repite solo si la impresora contesta ocupada
  (`server-error-busy`, 0x0507; la Brother medida nunca lo hace) o no abre la
  conexión (no se mandó nada), con esperas de 1, 2, 4, 8 y 15 s hasta
  `ipp_busy_retry_s`. Lo que la impresora pudo haber aceptado no se repite: no
  hay hojas dobles.
- `GET /health` muestra `colas`: por impresora, si hay un documento en curso y
  cuántos esperan.
- La cola vive en memoria: un solo proceso de uvicorn, nunca varios workers.
- El registro (`docker compose logs api | grep "IPP document"`) dice cuándo
  llegó cada documento, cuánto esperó su turno y a la impresora, cada hoja con
  su job-id y cada reintento, y el motivo de cada falla. Nunca escribe el enlace
  del PDF, solo su host (httpx quedó en WARNING: antes anotaba cada enlace con
  su llave).

### Pedido

`POST /document/{id}` con `pdf_url`, `copies` (1 a 10), `requesting_user_name`,
`document_format` (como antes) y, desde el contrato v2, `espera_max_s`: entero
de 0 a 86400, opcional; sin él no hay plazo, como antes. Un valor que no es
entero responde 422 sin encolar nada. La Pi anterior lo ignora.

### Respuesta

- Éxito: HTTP 200 como antes (`status`, `ipp_status`, `ipp_reason`, `bytes`,
  `copies`, `format` y, si se convirtió, `converted_from` y `pages`), más
  `espera_cola_s` (segundos que esperó su turno), `espera_impresora_s`
  (segundos que esperó a la impresora antes de mandar, sumando todas sus hojas;
  incluye lo que la Brother tarda en imprimir la hoja anterior del mismo
  documento) y `reintentos` (cuántas veces se repitió una hoja por ocupada o
  sin conexión).
- Falla: HTTP 503, nunca 502 (Cloudflare tapa el detalle de un 502):

  ```json
  {"detail": {"codigo": "ocupada_agotada", "paginas_total": 3, "paginas_enviadas": 1,
              "pagina_fallida": 2, "resultado_desconocido": true, "mensaje": "...",
              "estado_impresora": "detenida", "razones": ["media-empty"]}}
  ```

  | `codigo` | Qué pasó | `resultado_desconocido` |
  |---|---|---|
  | `pagina_fallida` | La impresora rechazó la hoja con un error IPP. | `false` si no había aceptado ninguna hoja, `true` si sí |
  | `sin_respuesta` | La impresora recibió la hoja y no contestó dentro de `ipp_timeout_s` (o el servicio se detuvo con el documento a medias). | siempre `true` |
  | `ocupada_agotada` | Siguió imprimiendo otra cosa o detenida hasta `espera_impresora_max_s`, siguió contestando 0x0507 hasta `ipp_busy_retry_s`, o se acabó `espera_max_s` antes de la primera hoja. | `false` si no salió ninguna hoja, `true` si ya salió alguna |
  | `impresora_no_responde` | Apagada o sin red: antes de la primera hoja, 3 consultas de estado seguidas sin respuesta (5 a 9 s); desde la hoja 2, sin respuesta hasta el tope. También si la conexión del trabajo no se abrió hasta `ipp_busy_retry_s`. | igual que la anterior |
  | `bajada_fallida` | No se pudo bajar el PDF (o tardó más de 30 s). | `false` |
  | `conversion_fallida` | No se pudo leer o convertir el PDF (o no estuvo listo en 90 s). | `false` |
  | `servicio_detenido` | El servicio se detuvo (despliegue o reinicio) antes de mandar el documento. Lo dice el registro: para entonces uvicorn ya cortó las peticiones abiertas. | `false` |

  `paginas_enviadas` cuenta las hojas que la impresora aceptó. Con
  `resultado_desconocido: false` se sabe que no salió nada de ese documento y se
  puede reintentar. Con `true` alguna hoja pudo haber salido: no reenviarlo sin
  mirar la bandeja.

  `estado_impresora` y `razones` vienen siempre. Con `ocupada_agotada` dicen qué
  tenía a la Brother: `"ocupada"` (imprimía otra cosa, contestó 0x0507 o el
  documento esperaba su turno detrás de otro) o `"detenida"` (`stopped`), y sus
  `printer-state-reasons` sin `none` ni el sufijo de gravedad (`-error`,
  `-warning`, `-report`): `media-empty`, `media-needed`, `media-jam`,
  `cover-open`. Un documento que vence en la cola detrás de otro que espera
  papel dice `"detenida"` con las razones de ese momento. Si no fue la Brother
  (el PDF no estuvo listo dentro del plazo), `null` y `[]`. Con cualquier otro
  código, siempre `null` y `[]`. El dashboard de antes no los lee y no le
  molestan.

### Opciones: `colas_ipp` en `printers.yml`

Van en una clave de nivel superior, `colas_ipp`, nunca dentro de la lista
`printers`. El código anterior (db39d6c, el que corría en la Pi el 1-dic-2026)
revienta con una clave que no conoce dentro de una impresora (TypeError en
`PrinterConfig(**item)`) e ignora una clave de afuera: así el mismo archivo
sirve para desplegar y para volver atrás (lo prueba `tests/test_config.py` con
el `config.py` de db39d6c y el `printers.yml` de la Pi). El código nuevo, además,
ya no se cae con una clave desconocida dentro de una impresora: la anota en el
registro y la ignora. Sin `colas_ipp`, todo como antes. Un cambio se aplica con
`docker compose restart api`.

```yaml
colas_ipp:
  brother:                 # el id de la impresora en printers
    ipp_format: image/jpeg
```

| Clave | Por omisión | Qué hace |
|-------|-------------|----------|
| `ipp_format` | `auto` | `auto`: PDF, luego PostScript, luego JPEG (un trabajo por hoja). `image/jpeg`: directo a JPEG (el mismo JPEG de la cascada: 200 dpi, calidad 92), convertido mientras espera su turno, sin los dos intentos que la Brother rechaza. `image/pwg-raster`: el documento entero en un solo trabajo, así nada de otro computador se mete entre sus hojas. |
| `ipp_pwg_type` | `srgb_8` | Solo con `image/pwg-raster`: `srgb_8` (color) o `sgray_8` (gris, pesa la mitad o menos). |
| `espera_impresora_max_s` | `60` | Antes de cada trabajo, hasta cuántos segundos se espera sin mandar nada mientras la impresora imprime otra cosa o está detenida (desde la hoja 2, 15 s más por cada copia de más). Una impresora que no contesta no espera esto antes de la primera hoja: a la tercera consulta seguida sin respuesta es `impresora_no_responde`. `0`: no se consulta el estado, como antes del contrato v2. |
| `ipp_busy_retry_s` | `45` | Hasta cuántos segundos se repite una hoja ocupada (0x0507) o sin conexión. |
| `ipp_timeout_s` | `120` | Espera de la respuesta a cada trabajo; pasado eso, la hoja queda `sin_respuesta`. |

Para partir: solo `ipp_format: image/jpeg` en la Brother, lo demás por
omisión. `image/pwg-raster` (`api/app/pwg_raster.py`) no necesita nada nuevo en
la imagen: dibuja cada página con pdftoppm a 300 dpi y la comprime en Python. Su
salida es igual byte a byte a la de libcups (las pruebas lo comparan en macOS) y
CUPS (`ippeveprinter` con `ippevepcl`) la lee entera. Viene apagado: antes de
dejarlo, probarlo en papel con una hoja.

Con JPEG (una hoja por trabajo y la espera entre hojas, mientras la Brother
imprime la anterior unos 9 s), un trabajo que alguien mande directo a la
Brother en ese rato puede quedar entre dos hojas del mismo documento, y si dura
más que `espera_impresora_max_s` el documento se corta ahí (`ocupada_agotada`
con `resultado_desconocido: true`). Solo `image/pwg-raster` lo evita del todo.

### Desplegar y volver atrás

Primero el dashboard (entiende a la Pi de antes y a la nueva) y después la
Pi. La imagen se arma con el servicio de antes andando, y el chequeo de que no
hay nada en curso va justo antes de reemplazarlo.

**Primer despliegue**, desde db39d6c. Su `/health` no trae `colas`, así que lo
que dice si hay algo en curso es su registro: db39d6c anota `IPP document` al
recibir cada `/document`, y si en los últimos 3 minutos no llegó ninguno no
queda nada en curso (los documentos de la tienda son de 1 a 4 hojas, unos 10 s
cada una).

```bash
cd ~/Impresoras-POS
git fetch origin
git checkout feat/cola-brother                     # o la rama de producción, ya con esto mezclado
cp api/config/printers.yml api/config/printers.yml.bak-$(date +%Y%m%d-%H%M%S)-cola
grep -q '^colas_ipp:' api/config/printers.yml || \
  printf '\ncolas_ipp:\n  brother:\n    ipp_format: image/jpeg\n' >> api/config/printers.yml
docker compose build api                           # imagen nueva (CMD con --timeout-graceful-shutdown 90); el servicio sigue andando
docker logs --since 3m impresoras-api 2>&1 | grep -c "IPP document"   # tiene que dar 0; si no, esperar y repetir
docker compose up -d --force-recreate --timeout 100 api
curl -s localhost:8000/health                      # ok true, printers 4, colas {}
docker logs --since 2m impresoras-api 2>&1 | grep -E "printers.yml|no dice su estado|Traceback" || echo "sin avisos"
```

`--timeout 100`: el contenedor de db39d6c se creó sin `stop_grace_period`
(medido el 1-dic-2026: `StopTimeout` vacío, o sea los 10 s de Docker); así, si
igual entró un documento entre el chequeo y el reemplazo, alcanza a terminar.
`colas_ipp` se puede agregar antes o después del código: el anterior la ignora.
«no dice su estado» en el registro quiere decir que la Brother no contestó la
consulta de estado y la cola manda sin esperar, como antes del contrato v2.

**Despliegues siguientes** (ya corre la cola): igual, pero el chequeo es
`curl -s localhost:8000/health`, con `colas` en `{}` o cada una con
`en_curso: false` y `esperando: 0`.

Para volver atrás, también sin documentos en curso:

```bash
cd ~/Impresoras-POS
git checkout claude/setup-raspberry-pi-n6NSD       # o: git checkout db39d6c
docker compose build api
curl -s localhost:8000/health                      # colas: {} o en_curso false y esperando 0
docker compose up -d --force-recreate --timeout 100 api
```

`colas_ipp` puede quedar en `printers.yml`: db39d6c arranca igual.

### Al detener el contenedor

Medido el 1-dic-2026 con uvicorn 0.32. Docker manda SIGTERM y, si el proceso
sigue vivo a los 100 s (`stop_grace_period: 100s`), SIGKILL, sin registro. Lo
que pasa antes, en orden:

1. uvicorn deja de aceptar conexiones y espera las peticiones en curso, también
   las de quien ya colgó (uvicorn no cancela una petición cuando el cliente se
   va, y un `/document` espera su documento), hasta 90 s
   (`--timeout-graceful-shutdown 90` en el CMD del Dockerfile). Pasado eso las
   cancela: quien siga conectado recibe un 500 (para el dashboard, sin
   confirmar) y el documento sigue en la cola. La cola trabaja durante todo este
   paso.
2. La app espera que la cola termine lo que tiene hasta completar 95 s desde el
   SIGTERM (`APAGADO_MAX_S`) y la detiene: lo que no se alcanzó a mandar queda
   `servicio_detenido` (antes decía `impresora_no_responde`, como si la Brother
   no contestara) y un documento a medias queda `sin_respuesta`.

Antes no había tope en el paso 1 y el paso 2 esperaba 90 s contados desde que
empezaba: con un `/document` abierto, el SIGKILL de los 100 s llegaba antes o a
mitad del paso 2. Con la cola vacía se detiene igual de rápido que siempre.

### Pruebas (sin papel)

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r api/requirements.txt -r api/requirements-dev.txt
cd api && ../.venv/bin/pytest
```

Usan una impresora IPP falsa en 127.0.0.1 que se porta como la Brother: no
contesta un trabajo mientras imprime el anterior (con todas sus copias),
contesta su estado (`idle`, `processing`, `stopped` con `media-empty-error`), y
puede quedar ocupada con un trabajo ajeno, sin papel a mitad de un documento o
sin contestar la consulta. La Brother apagada es un puerto cerrado.
`tests/test_apagado.py` arranca uvicorn con el CMD del Dockerfile y le manda
SIGTERM. Necesitan poppler (`pdftoppm`, `pdfinfo`, `pdftops`).
