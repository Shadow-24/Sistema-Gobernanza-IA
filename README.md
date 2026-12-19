
# Sistema-Gobernanza-IA

## Git LFS

`public/imports/ESTRUCTURAS_MT.csv` está versionado con Git LFS porque supera
el límite de 100 MB de un archivo Git normal. Instala Git LFS y ejecuta
`git lfs install` antes de clonar o trabajar con este repositorio. El uso de
almacenamiento y descargas LFS está sujeto a la cuota del propietario del repo.

## Desarrollo

Instala las dependencias de la interfaz y del servicio de predicción:

```powershell
npm install
python -m pip install -r requirements.txt
```

`xlsx` (SheetJS) se instala desde `https://cdn.sheetjs.com/`, donde SheetJS publica
las versiones corregidas (la de npm, 0.18.5, tiene avisos de seguridad sin
corrección). `npm install`/`npm ci` y los builds de Docker o Render necesitan
acceso a ese dominio; `package-lock.json` fija el hash `sha512` del paquete.

### PostgreSQL local

La aplicación guarda los datasets sectoriales, las cuentas/sesiones, eventos de
acceso y reportes generados en PostgreSQL. Copia `.env.example` a `.env` y
establece una contraseña propia para PostgreSQL y otra contraseña de al menos
12 caracteres para el supervisor inicial. Mantén `.env` fuera del control de
versiones.

En PowerShell:

```powershell
Copy-Item .env.example .env
# Edita .env y reemplaza los valores de ejemplo antes de continuar.
docker compose up -d
python -m pip install -r requirements.txt
npm install
npm run dev
```

`npm run dev` carga las variables de `.env`, inicia la API y sirve el frontend.
La API reintenta la conexión a PostgreSQL durante un máximo de 30 segundos al iniciar.
En el primer arranque, la API crea el esquema e importa los datasets sectoriales
y almacena el catálogo, las huellas y los datos estructurados derivados de los
archivos de `public/imports` en PostgreSQL. Los originales CSV, Excel y PDF se
mantienen de solo lectura junto a la API y se sirven por las rutas autenticadas;
de este modo no se transfieren archivos masivos como binarios a PostgreSQL. Debe
haber al menos una cuenta inicial configurada con
`SEED_ADMIN_USERNAME` y `SEED_ADMIN_PASSWORD`. Los siguientes cambios de fuente
se detectan por tamaño y fecha de modificación; solo los archivos que cambian se
vuelven a hashear e importar. Los reportes se guardan en
`reportes_generados/files`; los datos de PostgreSQL persisten en el volumen
`postgres_data`. En el primer arranque, los archivos legados asociados a
`reportes_generados/metadata.json` se copian al nuevo almacenamiento y aparecen
en el historial PostgreSQL.

Para parar PostgreSQL sin borrar sus datos:

```powershell
docker compose down
```

Si prefieres iniciar la API y la interfaz por separado en dos terminales de
PowerShell, carga `.env` antes de arrancar la API:

```powershell
$env:DATABASE_URL = (Get-Content .env | Where-Object { $_ -match '^DATABASE_URL=' } | Select-Object -First 1) -replace '^DATABASE_URL=', ''
python -m uvicorn api.main:app --reload --port 8000
```

En la segunda terminal, configura el puerto de proxy e inicia el frontend:

```powershell
$env:API_PORT = "8000"
npm run dev:web
```

La API `/api/forecasts` mantiene series XGBoost independientes para actividad
administrativa (denuncias SINADA, expedientes y resoluciones). Esas series no
son sustitutos de la demanda de hidrocarburos y no deben interpretarse como tal.
Son referencias experimentales con cobertura variable; no deben usarse para
decisiones operativas.

### Evaluación de demanda observada de combustibles

El modelo de demanda utiliza el libro `MNHL7-VentasCombustibles.xlsx`, con
`FCHA_DESPACHO` y `GALONES`, agregando las ventas observadas a nivel mensual.
Las ventas se consideran un indicador de demanda, no consumo final. La
preparación valida fechas y valores, elimina filas duplicadas exactas, conserva
los ceros observados y rechaza huecos mensuales en vez de imputarlos como cero.
El modelo crea rezagos y variables de calendario usando solo meses anteriores.
El modelo compara XGBoost puro con una mezcla de XGBoost y la media móvil de
tres meses. El peso de la media móvil se calibra por MAE en ventanas temporales
walk-forward del tramo de entrenamiento; el holdout final no se usa para elegir
ese peso. Si no hay suficientes ventanas o la mezcla no mejora el MAE, se usa
XGBoost puro. La evaluación final compara XGBoost puro, la estrategia elegida y
un baseline estacional de 12 meses sobre las mismas observaciones. El peso
seleccionado se guarda junto al artefacto para que los pronósticos posteriores
usen la misma estrategia.

Antes de entrenar, se revisan todos los archivos de `public/imports` y se
clasifican como objetivo, candidatos o excluidos con el motivo. Los precios de
`MNHL3-Estructura de precios combustibles.xlsx` y
`MNHL6-Precios combustibles.xlsx` se excluyen del modelo. Solo se evalúan las
series externas de EIA descritas abajo. Cada serie de precios se
alinea al mes siguiente para evitar usar información del propio mes pronosticado.
Una variable solo se incorpora si cuenta con al menos 24 meses de entrenamiento,
6 meses comparables de prueba, no tiene más de 2 meses de antigüedad y reduce el
MAE frente al XGBoost sin esa variable sobre las mismas fechas. Si ninguna fuente
cumple todos los criterios, se conserva el modelo basado en ventas. La pantalla
muestra cobertura, MAE comparativo y la razón de inclusión o exclusión por archivo.
La comparación de candidatos es exploratoria porque usa una sola ventana temporal;
no representa una validación independiente ni una mejora operativa garantizada.
Para horizontes futuros, si se selecciona una variable de precio, se mantiene
constante el último precio conocido y esa suposición se informa en el pronóstico.

La integracion opcional de EIA usa `EIA_API_KEY` desde `.env` y descarga por el
backend las series mensuales nacionales de precio minorista de gasolina regular
y diesel de EE. UU. Las series se mantienen como candidatas externas, se desplazan
un mes para evitar fuga temporal y solo se seleccionan si reducen el MAE temporal
frente al XGBoost sin esa serie. Son referencias del mercado estadounidense, no
precios peruanos. La respuesta se conserva en memoria durante seis horas; la clave
no se envia al navegador ni se registra en logs. La clave API gratuita se obtiene
en el portal oficial de EIA.

En **Dashboard Ejecutivo**, los roles Analista de Datos y Supervisor de
Cumplimiento pueden usar **Entrenar y evaluar**. El resultado incluye MAE,
RMSE, MAPE (o WAPE cuando hay reales iguales a cero), R², comparación entre
XGBoost puro, la estrategia híbrida y el baseline, ventanas de calibración,
predicciones del periodo de prueba, SHAP del componente XGBoost, versión, fecha
y cobertura. Las ventanas son históricas y pocas; su mejora no garantiza igual
desempeño futuro ni elimina la necesidad de actualizar la fuente.
Los modelos, métricas, predicciones trazables y tiempos de las operaciones del
modelo se guardan en PostgreSQL. La inicialización crea las tablas nuevas sin
eliminar tablas existentes.

Endpoints autenticados:

- `GET /api/demand-model/status`: estado, última evaluación y métricas.
- `POST /api/demand-model/train`: entrena, evalúa temporalmente y persiste el modelo (Analista de Datos o Supervisor).
- `POST /api/demand-model/evaluate`: ejecuta y persiste otra evaluación con la fuente actual (Analista de Datos o Supervisor).
- `POST /api/demand-model/predict` con `{"horizon_months": 1}`: predice de 1 a 12 meses con el último modelo, si la fuente no cambió desde el entrenamiento.
- `GET /api/demand-model/history`: historial de entrenamientos y predicciones.
- `GET /api/demand-model/governance-metrics`: métricas predictivas, trazabilidad y métricas de operación disponibles.

### AI TRiSM y evaluación de riesgos de IA

AI TRiSM no se implementa como otro modelo. Sus revisiones se presentan junto a cada evaluación de XGBoost; Cumplimiento conserva la matriz central de evidencias y responsables:

- La pantalla Demanda muestra trazabilidad, cobertura SHAP y controles con alcance de demanda; Gestión de Riesgos muestra los controles asociados al modelo vial junto a su evaluación y limitaciones.
- La matriz de Cumplimiento registra objetivos alineados por tema con ISO/IEC 27001:2022, ISO/IEC 38507:2022 e ISO 9001:2026. Cada control identifica si aplica a demanda, al modelo vial o a ambos; guarda estado, evidencia, usuario y fecha.
- El resumen inferior de Cumplimiento permite abrir el seguimiento de cada normativa y riesgo regulatorio: estado, fase, responsable, notas, documentos e historial se guardan en PostgreSQL. Solo el Supervisor de Cumplimiento con permiso de Cumplimiento puede modificarlos; la consulta requiere ese permiso.
- Cada control permite adjuntar PDF, Word, Excel, CSV, TXT o im?genes de hasta 10 MB. Los archivos se almacenan en PostgreSQL, se asocian al control, se registran con una huella SHA-256 y pueden descargarse con autenticaci?n. La carga queda restringida al Supervisor de Cumplimiento.
- El registro de riesgos de IA guarda sistema afectado, categoría, procedencia (observada, sintética o conceptual), evidencia, probabilidad, impacto, responsable y tratamiento. No precarga riesgos ficticios.
- Los usuarios con permiso de Riesgos pueden registrar riesgos; el Supervisor de Cumplimiento actualiza estado y tratamiento. Solo este rol puede evaluar controles y marcarlos conformes, y el servidor exige evidencia para hacerlo.

Endpoints autenticados: `GET /api/ai-governance/controls?scope=demanda|vial|todos` (scope opcional), `PATCH /api/ai-governance/controls/{control_id}`, `GET /api/ai-governance/risks`, `POST /api/ai-governance/risks` y `PATCH /api/ai-governance/risks/{risk_id}`. PostgreSQL crea las tablas al iniciar, sin borrar datos existentes.

El seguimiento de normativas y riesgos regulatorios usa `GET /api/compliance/followups`, `PATCH /api/compliance/followups/{item_type}/{item_id}`, `GET /api/compliance/followups/{item_type}/{item_id}/events` y las rutas `/documents` asociadas para adjuntar, descargar y eliminar evidencia.

Las relaciones con ISO son una matriz temática académica, no una transcripción oficial de cláusulas ni evidencia de conformidad organizacional, certificación o auditoría independiente. “Conforme” es una autoevaluación del supervisor con evidencia referenciada. XGBoost vial no estima accidentes por viaje ni riesgos genéricos y no elige mitigaciones. La métrica de controles representa la proporción marcada conforme con evidencia; el tiempo de detección sigue no disponible porque aún no hay marcas de tiempo verificables.

La cobertura de controles se obtiene ahora del registro de autoevaluación
descrito arriba. El tiempo de detección de riesgos, las pruebas de seguridad,
la detección de riesgos de IA y la utilidad percibida siguen pendientes o no
disponibles hasta contar con registros verificables. La comparación
AS-IS/TO-BE no se declara validada sin datos AS-IS. SHAP solo se reporta como
disponible cuando la explicación se calcula correctamente.
Inspecciona los avisos de cobertura: los datos de ventas del repositorio llegan
a mayo de 2025 y no representan demanda actual en 2026. Instala las nuevas
dependencias del backend con `python -m pip install -r requirements.txt`. Las
pruebas enfocadas se ejecutan con:

```powershell
python -m unittest discover -s tests -v
```

El CSV CDCLyOPDH registra instalaciones y capacidad histórica, no existencias
actuales de inventario. Las ventas y los precios observados proceden de libros
Excel sectoriales; su cobertura temporal varía por serie. No hay datos de rutas
de transporte ni sensores ambientales para predecir transporte o clima. Los
registros IPASH son muestreos ambientales históricos y no se usan como alertas
en tiempo real. Al actualizar los archivos fuente, la API sincroniza los
cambios al iniciar.

El Resumen Ejecutivo también carga datos estructurados de 2026 desde los libros
de determinación de canon y de supervisiones/PAS. Solo presenta los meses con
registros válidos y muestra por separado la cobertura de cada fuente; los
valores no disponibles no se completan ni se extrapolan.
Los módulos de resumen, riesgos, trazabilidad y pronósticos utilizan las series
estructuradas de los CSV y libros Excel según el tema: determinación y
supervisión, producción/exportación/transporte y distribución de gas, ventas y
precios de combustibles, GLP, comercio exterior y multas. Cada indicador muestra
el periodo de su serie; no se combinan unidades ni se presentan los PDF anuales
y mensuales como observaciones adicionales cuando repiten las cifras de Excel.
La sección **Fuentes** presenta el catálogo autenticado de archivos originales,
con descarga y vista previa limitada para CSV y XLSX de hasta 20 MB. También
resume los registros de agentes, instalaciones y medios autorizados, los
muestreos IPASH por componente/año, los precios anonimizados del periodo más
reciente y los rangos del registro de precios minoristas. Estos registros
administrativos no se interpretan como existencias, envíos, rutas recorridas ni
mediciones de sensores; tampoco se generan alertas ambientales sin umbrales
configurados. Los originales se sirven desde la API autenticada, no como
archivos públicos del frontend (tampoco en `npm run dev`: Vite ya no expone
`public/imports`).
Los módulos seleccionan automáticamente el último periodo disponible en cada
fuente; las coberturas pueden diferir y las secciones conceptuales o simuladas
se identifican como tales. El historial de reportes se muestra del más reciente
al más antiguo y su periodo se configura al generar cada reporte.
Los reportes incorporan las observaciones operativas del periodo seleccionado
para las tendencias, el transporte de gas, la distribución y las ventas; no
presentan datos de rutas, existencias o alertas que no estén en las fuentes.

### Reportes generados y registro de accesos

- **Archivos fuente (permiso Fuentes).** `GET /api/source-files`,
  `GET /api/source-files/{archivo}` y `GET /api/source-files/{archivo}/preview`
  exigen el permiso `fuentes`; sin él responden 403 ("No tienes permiso para
  consultar las fuentes de datos.") y no se registra ningún evento. Al retirar
  ese permiso con `PATCH /api/users/{usuario}`, la cuenta deja de poder listar,
  descargar o previsualizar los originales. Cada descarga permitida registra
  una "Consulta de fuente" y cada vista previa una "Vista previa de fuente".
- **Datos derivados para reportes (permiso del módulo).** Los reportes no
  descargan archivos originales. La sección Hidrocarburos del Dashboard
  Ejecutivo (y la pestaña Dashboard > Hidrocarburos) usa
  `GET /api/datasets/hydrocarbons`, que devuelve las determinaciones mensuales
  (`Determinación+AAAA.xlsx`) y las supervisiones/PAS (`MNHL1-PAS HL.xlsx`) ya
  extraídas al importar y guardadas en `sector_datasets` (clave
  `hydrocarbonData`). Exige el permiso `dashboard`, el mismo que el servidor
  exige para generar un Dashboard Ejecutivo, de modo que todo rol autorizado a
  generarlo obtiene los datos de hidrocarburos aunque no tenga `fuentes`, y
  generar el reporte no añade eventos "Consulta de fuente".
- **Registro.** Al guardar un reporte (`POST /api/generated-reports`) se
  comprueban el rol, el permiso `reportes` y el permiso del módulo del tipo de
  reporte (`REPORT_PERMISSION_BY_TYPE` en `api/access_policy.py`), y se
  registra un único evento "Generación de reporte".
- Cada usuario solo lista y descarga los reportes de los tipos que su rol puede
  generar y de cuyos módulos tiene permiso (la misma matriz de
  `api/access_policy.py`). Los reportes del historial anterior con un tipo
  desconocido solo los ve el Supervisor de Cumplimiento.
- `MAX_REPORT_BYTES` (opcional, por defecto 50 MB) limita el tamaño de cada
  reporte que el navegador sube a `POST /api/generated-reports`; si se supera,
  la API responde HTTP 413. El cuerpo se escribe por bloques en un archivo
  temporal (`.{id}.part`) que se borra en cualquier fallo, sin cargarlo entero
  en memoria. `MAX_CONCURRENT_REPORT_UPLOADS` (por defecto 4) limita las subidas
  simultáneas; al superarlo la API responde 429 con `Retry-After: 5`.
  `MAX_REPORT_UPLOADS_PER_USER` (por defecto 1) limita las subidas simultáneas de
  un mismo usuario (429 con otro mensaje, también con `Retry-After: 5`), y
  `REPORT_UPLOAD_TIMEOUT_SECONDS` (por defecto 120) es el plazo total para leer el
  cuerpo: si se agota, la API responde 408, borra el `.part` y libera las plazas.
  Al arrancar se eliminan los `.*.part` de más de 1 hora. Caddy aplica además
  `request_body max_size 60MB`, que debe mantenerse por encima de
  `MAX_REPORT_BYTES`, y `read_body 150s` para cortar cuerpos lentos en el proxy;
  debe quedar por encima de `REPORT_UPLOAD_TIMEOUT_SECONDS` para que sea la API
  quien responda 408 (con 120 s, una subida de 50 MB necesita ~3,5 Mbit/s).
  `read_body` se aplica a todas las peticiones que pasan por Caddy, no solo a los
  reportes. Los contadores de subidas viven en memoria de cada proceso: con varios
  workers de uvicorn (p. ej. `WEB_CONCURRENCY`) los topes efectivos se multiplican
  por el número de workers; las imágenes actuales arrancan uno solo.
- **Límites del cuerpo por ruta (antes de autenticar).** Las peticiones
  `POST`/`PUT`/`PATCH` a `/api/*` pasan por un middleware ASGI
  (`RequestBodyLimitMiddleware` en `api/main.py`) que acota tamaño y duración del
  cuerpo antes de comprobar la sesión y antes de que FastAPI/Starlette parsee JSON o
  multipart (que vuelca a disco las partes de más de 1 MB sin tope propio). El tope
  depende de la ruta, no del `Content-Type` que declare el cliente:
  - Por defecto (todas las rutas JSON): 1 MB y 30 s (`MAX_JSON_BODY_BYTES`, techo
    16 MB; `JSON_BODY_TIMEOUT_SECONDS`, techo 600 s).
  - Las cuatro rutas de documentos y evidencias (auditorías, riesgos detectados,
    seguimientos de cumplimiento y controles de IA): 12 MB (`MAX_FORM_BODY_BYTES`), y
    `POST /api/ai-governance/risks` (hasta 5 archivos de 10 MB): 52 MB. Solo con
    `multipart/form-data`; con otro tipo (urlencoded incluido) se aplica el tope JSON.
    Plazo `REQUEST_BODY_TIMEOUT_SECONDS` (150 s, siempre al menos
    `REPORT_UPLOAD_TIMEOUT_SECONDS` + 30 s).
  - Cuerpo crudo de `POST /api/generated-reports` (único endpoint que lo lee): 60 MB
    (`MAX_REQUEST_BODY_BYTES`, nunca por debajo de `MAX_REPORT_BYTES` + 2 MB, para que
    gane el 413 propio del endpoint) y `REQUEST_BODY_TIMEOUT_SECONDS`. El endpoint
    conserva sus límites (`MAX_REPORT_BYTES`, `REPORT_UPLOAD_TIMEOUT_SECONDS`,
    413/408/429 con sus mensajes).
  Si se añade un endpoint con archivos, hay que registrarlo en
  `SINGLE_FILE_FORM_PATH_PATTERNS` o `MULTI_FILE_FORM_PATHS` (una prueba lo exige).
  Si `Content-Length` supera el límite se responde 413 sin invocar la aplicación; si
  el cuerpo llega por bloques se corta con 413 al superarlo, y si el plazo se agota,
  408 (el mensaje indica los segundos aplicables). Una petición con más de una
  cabecera `Content-Type` o `Content-Length` recibe 400. Todas estas respuestas, y
  cualquier respuesta de la aplicación enviada antes de leer el cuerpo declarado
  (p. ej. un 401), llevan `Connection: close` para que el cliente no pueda seguir
  enviando bytes por la misma conexión. Además, FastAPI acota los formularios
  (`form_limits`: 10 archivos, 10 campos, 256 KB por campo de texto).
  uvicorn (con httptools) no limita el tamaño ni el tiempo de las cabeceras: la API
  debe exponerse siempre detrás de un proxy que sí lo haga (Caddy en
  `docker-compose.prod.yml`, el borde de Render en `Dockerfile.render`), nunca con su
  puerto publicado directamente.
- `GET /api/datasets` solo devuelve `facilities`, `complaints`, `fuelDictionary`,
  `cases` y `resolutions` (`PUBLIC_DATASET_KEYS`); el resto tiene endpoint propio:
  hidrocarburos exige Dashboard y `GET /api/datasets/operations` (datos
  operativos sectoriales agregados, usados por Dashboard y Riesgos) solo exige
  sesión. `GET /api/datasets/imported` exige el permiso
  Fuentes. Las consultas y descargas de reportes las registra el
  servidor (`Consulta de reporte`, `Descarga de reporte`, también las denegadas).
- `POST /api/access-events` solo acepta las acciones que registra la interfaz
  (`CLIENT_ACCESS_ACTIONS` en `api/main.py`) y rechaza en `resource` los
  caracteres de control e invisibles (marcas bidi, ancho cero). Los eventos de inicio y cierre de
  sesión, generación de reportes o consulta de fuentes los escribe el servidor.
- Los archivos de `public/imports` no se publican como estáticos: los
  originales solo se obtienen por `/api/source-files/{nombre}` (sesión y permiso
  Fuentes) y los datos derivados por `/api/datasets/*`. Solo `public/pdfjs`
  (fuentes de PDF.js) se copia al build. El servidor de desarrollo de Vite
  también los bloquea (HTTP 403 en `/public/imports/...`, incluida la ruta
  `/@fs/`) mediante `server.fs.deny` y una regla en el plugin
  `servePublicAssets` de `vite.config.ts`.

En producción, configura un proxy inverso que dirija las rutas `/api/*` al
servicio Python; el proxy de Vite solo aplica durante el desarrollo.

## Despliegue con Docker y HTTPS

El archivo `docker-compose.prod.yml` publica la aplicación en un único dominio:
Caddy entrega el frontend React y enruta `/api/*` a FastAPI. PostgreSQL no tiene
puertos expuestos al exterior. Los reportes y la base de datos permanecen en
volúmenes Docker; los datos fuente se copian a la imagen de la API solo para su
procesamiento interno.

En un servidor Linux con Docker Compose instalado:

```bash
git clone https://github.com/Shadow-24/Sistema-Gobernanza-IA.git
cd Sistema-Gobernanza-IA
git lfs install && git lfs pull
cp .env.production.example .env.production
# Edita .env.production: dominio real, correo ACME y contraseñas aleatorias.
docker compose --env-file .env.production -f docker-compose.prod.yml up -d --build
```

Antes de iniciar, crea un registro DNS `A` para `APP_DOMAIN` que apunte a la IP
pública del servidor y permite los puertos TCP 80 y 443 en el firewall. Caddy
obtiene y renueva automáticamente el certificado HTTPS. Accede después desde
Chrome mediante `https://APP_DOMAIN`.

No subas `.env.production` al repositorio. Para comprobar el estado usa
`docker compose --env-file .env.production -f docker-compose.prod.yml ps` y
para consultar el inicio de la API usa `docker compose --env-file .env.production -f docker-compose.prod.yml logs -f api`.

### Alternativa administrada: Render

Para desplegar sin administrar Docker local, crea primero una instancia PostgreSQL
en Render y luego un **Web Service** desde este repositorio. En la configuración
del servicio selecciona **Docker**, indica `Dockerfile.render` y configura la
ruta de salud como `/api/health/database`. Render entrega la aplicación completa
en un solo servicio: el frontend compilado y las rutas `/api/*` de FastAPI.
FastAPI abre el puerto inmediatamente y sincroniza los archivos fuente con
PostgreSQL en segundo plano. La ruta `/api/health/database` comprueba solo la
conexión con PostgreSQL para que Render no mantenga el despliegue pendiente
durante la importación inicial. Mientras los datos se preparan, las demás rutas
`/api/*` responden HTTP 503; el login y las rutas de sesión quedan disponibles
apenas estén listos el esquema y el supervisor inicial. `/api/health/auth`
indica cuándo ya se puede iniciar sesión y `/api/health/ready` cuándo terminó
la importación. Revisa los logs hasta ver `Fuentes sincronizadas` antes de usar
los módulos de datos por primera vez.

Agrega como variables de entorno `DATABASE_URL` (la **Internal Database URL** de
la instancia PostgreSQL de Render), `SEED_ADMIN_USERNAME`,
`SEED_ADMIN_PASSWORD`, `SEED_ADMIN_NAME` y, opcionalmente, `EIA_API_KEY`.
No copies una URL pública de PostgreSQL ni publiques sus credenciales.
