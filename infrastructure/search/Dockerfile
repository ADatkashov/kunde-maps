FROM python:3.12-slim
WORKDIR /app
# psycopg[binary] needs glibc wheels; the slim base keeps the image small without musl wheel gaps.
RUN pip install --no-cache-dir "psycopg[binary]" psycopg-pool
COPY services/search/server.py /app/server.py
COPY services/search/pgstore.py /app/pgstore.py
COPY services/search/protection.py /app/protection.py
COPY services/search/apikeys.py /app/apikeys.py
COPY services/search/addresses.py /app/addresses.py
COPY services/search/textnorm.py /app/textnorm.py
COPY services/search/categories.py /app/categories.py
COPY services/search/places.py /app/places.py
COPY services/search/build_index.py /app/build_index.py
COPY services/search/provision_index.py /app/provision_index.py
ENV PYTHONUNBUFFERED=1 PORT=10000 MAPS_SEARCH_DB=/data/kazakhstan-search.sqlite3
RUN addgroup --system maps && adduser --system --ingroup maps maps && mkdir -p /data && chown maps:maps /data
USER maps
EXPOSE 10000
# PostGIS mode (MAPS_SEARCH_DSN set) loads data with the pgstore.py load job instead of downloading the
# SQLite index file; SQLite mode keeps the original provision-then-serve flow.
CMD ["sh", "-c", "if [ -z \"$MAPS_SEARCH_DSN\" ]; then python /app/provision_index.py || exit 1; fi; exec python /app/server.py"]
