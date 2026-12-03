FROM node:22-alpine AS build

WORKDIR /app

COPY package.json package-lock.json* ./
RUN npm install

COPY . .

# Variáveis do Vite são lidas no build (ver README, seção "Front-end").
ARG VITE_AUTH_PROVIDER=local
ARG VITE_ADMIN_EMAILS=
# Login nativo (RF-13): só a região e o App client público; não há Hosted UI nem URL de retorno
ARG VITE_COGNITO_REGION=sa-east-1
ARG VITE_COGNITO_CLIENT_ID=
ENV VITE_AUTH_PROVIDER=$VITE_AUTH_PROVIDER     VITE_ADMIN_EMAILS=$VITE_ADMIN_EMAILS     VITE_COGNITO_REGION=$VITE_COGNITO_REGION     VITE_COGNITO_CLIENT_ID=$VITE_COGNITO_CLIENT_ID

RUN npm run build

FROM nginx:alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
