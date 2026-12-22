FROM node:20-alpine AS front
WORKDIR /front
COPY front/package.json front/package-lock.json ./
RUN npm ci
COPY front/ ./
RUN npm run build

FROM python:3.14-slim AS wheels
RUN apt-get update && apt-get install -y --no-install-recommends build-essential
COPY ucs/requirements.txt /
RUN pip wheel --no-cache-dir -w /wheels -r /requirements.txt

FROM python:3.14-slim AS app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=wheels /wheels /wheels
RUN pip install --no-cache-dir --no-index /wheels/*.whl && rm -rf /wheels && useradd --system ucs
WORKDIR /ucs
COPY ucs/ ./
RUN DJANGO_SETTINGS_MODULE=ucs.settings python manage.py collectstatic --noinput
ENV DJANGO_SETTINGS_MODULE=ucs.settings_docker
USER ucs
CMD ["sh", "-c", "python manage.py migrate --noinput && exec uwsgi --master --processes 8 --socket :9100 --module ucs.wsgi:application --harakiri 60 --die-on-term --need-app"]

FROM nginx:1.28-alpine AS web
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY docker/ucs_app.conf /etc/nginx/ucs_app.conf
COPY --from=front /front/dist /srv/front
COPY --from=app /ucs/static /srv/static
