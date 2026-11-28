# syntax=docker/dockerfile:1
FROM node:22-alpine

WORKDIR /app

# python3, pip and zip are required by the /export endpoint, which spawns
# exports/doExport.py (imports 'requests' and 'mega.py'; calls 'zip' for
# exports over 1000 records). node:22-alpine ships none of these.
# mega.py pins tenacity<6, but tenacity 5.x is broken on Python 3.12+
# (uses the removed asyncio.coroutine), so a newer tenacity is installed
# over it afterwards (--no-deps so pip does not re-resolve mega.py's pin).
RUN apk add --no-cache python3 py3-pip zip \
 && pip3 install --break-system-packages --no-cache-dir requests mega.py \
 && pip3 install --break-system-packages --no-cache-dir --no-deps tenacity==8.5.0

# Copy only the manifests first: this layer is cached until dependencies
# change, so code edits rebuild fast. npm ci installs exactly from the
# lockfile (ts-node and typescript are regular dependencies of this
# project, so ts-node stays available at runtime).
COPY package.json package-lock.json ./
RUN npm ci && npm cache clean --force \
 && chown -R node:node /app

COPY --chown=node:node . .

# node:22-alpine ships a non-root 'node' user; /app/exports must be
# writable by it because doExport.py writes job CSVs/zips there.
USER node

EXPOSE 3000
CMD ["npx", "ts-node", "index.ts"]
