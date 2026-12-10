-- =====================================================================
-- Vitrine Diária: estrutura do banco no Supabase
-- Como usar: Supabase > SQL Editor > New query > colar tudo > Run.
-- Pode rodar de novo sem problema: nada é apagado nem duplicado.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. Tabela das mídias (uma linha por foto/vídeo enviado)
-- ---------------------------------------------------------------------
create table if not exists public.midias (
    nome           text primary key,
    status         text not null
                   check (status in ('pendente', 'publicando', 'agendado', 'publicado')),
    post_id        text,
    data_agendada  timestamp without time zone,  -- horário local (FUSO_HORARIO)
    atualizado_em  timestamptz not null default now()
);

-- ---------------------------------------------------------------------
-- 2. Tabela de configurações (chave -> valor em JSON)
-- ---------------------------------------------------------------------
create table if not exists public.configuracoes (
    chave          text primary key,
    valor          jsonb,
    atualizado_em  timestamptz not null default now()
);

-- ---------------------------------------------------------------------
-- 3. Segurança (Row Level Security)
-- RLS ligado e SEM nenhuma política = ninguém acessa pela API com a
-- chave "anon" ou com usuário logado. Só a chave service_role (usada
-- apenas pelo servidor, guardada no Secret Manager) ignora o RLS.
-- NÃO crie políticas aqui: o navegador nunca fala direto com o banco.
-- ---------------------------------------------------------------------
alter table public.midias        enable row level security;
alter table public.configuracoes enable row level security;

-- ---------------------------------------------------------------------
-- 4. Bucket privado para os arquivos (limite de 50 MB por arquivo)
-- ---------------------------------------------------------------------
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('midias', 'midias', false, 52428800,
        array['image/jpeg', 'image/png', 'video/mp4', 'video/quicktime'])
on conflict (id) do nothing;
