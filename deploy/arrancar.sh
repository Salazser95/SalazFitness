#!/bin/sh
# Arranque del backend: espera a MySQL, migra, y levanta gunicorn.
set -e

cd /srv/wger

echo "Esperando a MySQL en ${SALAZ_DB_HOST}:${SALAZ_DB_PORT}..."
# Se comprueba con el propio Django y no con un `nc`: asi se valida que la
# conexion funciona con estas credenciales, no solo que el puerto esta abierto.
intentos=0
until python manage.py check --database default >/dev/null 2>&1; do
    intentos=$((intentos + 1))
    if [ "$intentos" -gt 60 ]; then
        echo "MySQL no responde despues de 60 intentos. Se aborta." >&2
        python manage.py check --database default
        exit 1
    fi
    sleep 2
done

echo "Aplicando migraciones..."
python manage.py migrate --noinput

# wger deja la tabla core_language (y otras tablas de referencia) vacias tras
# migrate: normalmente las rellena "wger bootstrap", que aqui no se ejecuta
# porque tambien crea un superusuario "admin"/"adminadmin" con contrasena
# conocida, algo inaceptable en un servidor expuesto por el tunel. En su
# lugar se cargan aqui solo los datos de referencia (mismos fixtures y mismo
# orden que wger.tasks.load_fixtures), sin tocar usuarios. Sin esto, crear
# cualquier usuario falla: UserProfile.notification_language exige que ya
# exista Language con id=2 (ingles). loaddata es idempotente, se puede repetir
# en cada arranque sin problema.
echo "Cargando datos de referencia (idiomas, unidades, equipamiento, musculos, ejercicios)..."
python manage.py loaddata languages.json
python manage.py loaddata groups.json
python manage.py loaddata licenses.json
python manage.py loaddata setting_repetition_units.json
python manage.py loaddata setting_weight_units.json
python manage.py loaddata equipment.json
python manage.py loaddata muscles.json
python manage.py loaddata categories.json
python manage.py loaddata exercise-base-data.json
python manage.py loaddata translations.json

echo "Creando la tabla de cache..."
# Es donde DRF lleva la cuenta del limite de peticiones por IP. Idempotente:
# si ya existe, no hace nada.
python manage.py createcachetable

echo "Recopilando estaticos..."
python manage.py collectstatic --noinput

# La cuenta de prueba solo se crea si se pide explicitamente. En un servidor
# de verdad no interesa que exista un usuario con contrasena conocida.
if [ -n "${SALAZ_CREAR_USUARIO_PRUEBA}" ]; then
    echo "Creando la cuenta de prueba salaz1..."
    python manage.py crear_usuario salaz1 --password "${SALAZ_CREAR_USUARIO_PRUEBA}"
fi

# Clave RSA del login de la app (ver el comentario de JWT en
# salaz_settings_prod.py). Si el .env no trae JWT_PRIVATE_KEY/JWT_PUBLIC_KEY,
# se genera aqui UNA vez, antes de arrancar gunicorn, y se exporta como
# variable de entorno real: asi la heredan por igual los tres workers de
# gunicorn. Generarla dentro de settings.py sin este paso daba una clave
# DISTINTA por worker (cada uno importa el modulo de ajustes por su cuenta, no
# hay --preload): el login parecia funcionar un instante y fallaba en cuanto
# la siguiente peticion caia en otro worker, con la sesion firmada por una
# clave que ese worker no reconocia -- "la sesion ha caducado" a los pocos
# segundos, sin haber caducado nada de verdad.
if [ -z "${JWT_PRIVATE_KEY}" ] || [ -z "${JWT_PUBLIC_KEY}" ]; then
    echo "Generando clave JWT para esta ejecucion (no hay JWT_PRIVATE_KEY/JWT_PUBLIC_KEY en el .env)..."
    claves="$(python manage.py generate-jwt-keys)"
    export JWT_PRIVATE_KEY="$(printf '%s\n' "$claves" | grep '^JWT_PRIVATE_KEY=' | cut -d= -f2-)"
    export JWT_PUBLIC_KEY="$(printf '%s\n' "$claves" | grep '^JWT_PUBLIC_KEY=' | cut -d= -f2-)"
    if [ -z "${JWT_PRIVATE_KEY}" ] || [ -z "${JWT_PUBLIC_KEY}" ]; then
        echo "No se ha podido generar la clave JWT (salida inesperada de generate-jwt-keys)." >&2
        exit 1
    fi
fi

# Cuenta las compras a SkarOS en un proceso aparte, para que la app nunca espere
# por ello. Uno solo, no uno por worker. Si se cae, vuelve a empezar al minuto.
if [ -n "${SALAZ_SKAROS_URL}" ] && [ -n "${SALAZ_SKAROS_CLAVE}" ]; then
    echo "Arrancando el envio de compras a SkarOS..."
    until python manage.py enviar_compras --bucle; do sleep 60; done &
fi

echo "Arrancando gunicorn..."
exec gunicorn wger.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers "${SALAZ_WORKERS:-3}" \
    --timeout 120 \
    --access-logfile - \
    --error-logfile -
