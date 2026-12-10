# Imagem do painel (Vitrine Diária) para o Google Cloud Run
FROM python:3.12-slim

# Sem arquivos .pyc e com logs aparecendo na hora no Cloud Run
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Usuário sem privilégios de root para rodar o app
RUN useradd --create-home --uid 10001 app

WORKDIR /app

# Dependências primeiro: assim o Docker reaproveita o cache
# quando só o código muda
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Código do projeto (o .dockerignore deixa de fora segredos e dados locais)
COPY . .

# No Cloud Run os dados ficam no Supabase
ENV ARMAZENAMENTO=supabase \
    FUSO_HORARIO=America/Sao_Paulo

# O código fica do root (só leitura); o app roda como "app"
USER app

# O Cloud Run envia a porta na variável PORT (padrão 8080)
EXPOSE 8080

CMD ["python", "painel.py"]
