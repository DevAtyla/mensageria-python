import os
import smtplib
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from pydantic import (
    BaseModel,
    EmailStr,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)


# ---------------------------------------------------------------------------
# Exceções customizadas
# ---------------------------------------------------------------------------

class MensageriaError(Exception):
    """Erro base do sistema de mensageria."""


class ConexaoError(MensageriaError):
    """Falha ao conectar ou autenticar no servidor SMTP."""


class EnvioError(MensageriaError):
    """Falha ao enviar a mensagem."""


class AnexoError(MensageriaError):
    """Arquivo de anexo inválido ou inacessível."""


# ---------------------------------------------------------------------------
# Data classes (implemented with Pydantic)
# ---------------------------------------------------------------------------

class Anexo(BaseModel):
    """Representa um arquivo a ser anexado ao e-mail."""

    caminho: str
    nome_exibicao: Optional[str] = None

    model_config = {"frozen": True}

    @field_validator("caminho")
    @classmethod
    def validar_caminho(cls, v: str) -> str:
        if not os.path.isfile(v):
            raise AnexoError(f"Arquivo não encontrado: '{v}'")
        return v

    @property
    def nome(self) -> str:
        return self.nome_exibicao or os.path.basename(self.caminho)

    def para_mime(self) -> MIMEBase:
        """Converte o arquivo em uma parte MIME pronta para ser anexada."""
        try:
            with open(self.caminho, "rb") as f:
                parte = MIMEBase("application", "octet-stream")
                parte.set_payload(f.read())
        except OSError as exc:
            raise AnexoError(f"Erro ao ler o arquivo '{self.caminho}': {exc}") from exc

        encoders.encode_base64(parte)
        parte.add_header("Content-Disposition", "attachment", filename=self.nome)
        return parte


class Mensagem(BaseModel):
    """Representa uma mensagem de e-mail com corpo HTML e anexos opcionais."""

    assunto: str = Field(..., min_length=1, description="Assunto do e-mail.")
    destinatarios: list[EmailStr] = Field(..., min_length=1, description="Lista de destinatários.")
    corpo_html: str = Field(..., min_length=1, description="Corpo da mensagem em HTML.")
    remetente_nome: Optional[str] = None
    anexos: list[Anexo] = Field(default_factory=list)

    @field_validator("assunto", "corpo_html")
    @classmethod
    def nao_pode_ser_vazio(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("O campo não pode conter apenas espaços em branco.")
        return v

    def adicionar_anexo(self, caminho: str, nome_exibicao: Optional[str] = None) -> "Mensagem":
        """Adiciona um anexo à mensagem (interface fluente)."""
        novo_anexo = Anexo(caminho=caminho, nome_exibicao=nome_exibicao)
        # BaseModel é imutável por padrão; usamos model_copy para criar nova instância
        return self.model_copy(update={"anexos": [*self.anexos, novo_anexo]})

    def montar(self, email_remetente: str) -> MIMEMultipart:
        """Monta e retorna o objeto MIME completo pronto para envio."""
        msg = MIMEMultipart("mixed")
        msg["Subject"] = self.assunto
        msg["To"] = ", ".join(self.destinatarios)

        nome_display = self.remetente_nome or email_remetente
        msg["From"] = f"{nome_display} <{email_remetente}>"

        msg.attach(MIMEText(self.corpo_html, "html", "utf-8"))

        for anexo in self.anexos:
            msg.attach(anexo.para_mime())

        return msg


# ---------------------------------------------------------------------------
# Configuração do servidor SMTP
# ---------------------------------------------------------------------------

class ConfiguracaoSMTP(BaseModel):
    """Agrupa as configurações de conexão com o servidor SMTP."""

    host: str = Field(..., min_length=1)
    porta: int = Field(..., gt=0, le=65535)
    usuario: EmailStr
    senha: SecretStr
    usar_ssl: bool = True
    timeout: int = Field(default=10, gt=0)

    model_config = {"frozen": True}

    @model_validator(mode="after")
    def validar_porta_ssl(self) -> "ConfiguracaoSMTP":
        portas_ssl = {465}
        portas_tls = {587, 25}
        if self.usar_ssl and self.porta in portas_tls:
            raise ValueError(
                f"A porta {self.porta} é tipicamente usada com STARTTLS. "
                "Defina usar_ssl=False ou use a porta 465."
            )
        if not self.usar_ssl and self.porta in portas_ssl:
            raise ValueError(
                f"A porta {self.porta} é tipicamente usada com SSL. "
                "Defina usar_ssl=True ou use a porta 587."
            )
        return self

    # Atalhos para provedores populares
    @classmethod
    def gmail(cls, usuario: str, senha: SecretStr) -> "ConfiguracaoSMTP":
        # TODO: Validar se funciona
        return cls(host="smtp.gmail.com", porta=465, usuario=usuario, senha=senha)

    @classmethod
    def outlook(cls, usuario: str, senha: SecretStr) -> "ConfiguracaoSMTP":
        # TODO: Validar se funciona
        return cls(host="smtp.office365.com", porta=587, usuario=usuario, senha=senha, usar_ssl=False)


# ---------------------------------------------------------------------------
# Classe principal
# ---------------------------------------------------------------------------

class Mensageria:
    """
    Sistema de envio de e-mails via SMTP.

    Suporta corpo em HTML e anexos de arquivos.
    Utiliza exclusivamente as bibliotecas built-in smtplib e email para
    transporte, e Pydantic para validação dos modelos de dados.

    Exemplo de uso:
        config = ConfiguracaoSMTP.gmail("usuario@gmail.com", "senha_de_app")
        mensageria = Mensageria(config)

        msg = Mensagem(
            assunto="Relatório Mensal",
            destinatarios=["destino@email.com"],
            corpo_html="<h1>Olá!</h1><p>Segue o relatório em anexo.</p>",
        )
        msg = msg.adicionar_anexo("relatorio.pdf")

        mensageria.enviar(msg)
    """

    def __init__(self, configuracao: ConfiguracaoSMTP) -> None:
        self._config = configuracao

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def enviar(self, mensagem: Mensagem) -> None:
        """
        Envia uma mensagem de e-mail.

        Raises:
            ConexaoError: Se não for possível conectar ou autenticar no servidor.
            EnvioError: Se o envio falhar após a autenticação.
        """
        mime = mensagem.montar(self._config.usuario)

        try:
            smtp = self._conectar()
        except (smtplib.SMTPException, OSError) as exc:
            raise ConexaoError(f"Falha ao conectar em {self._config.host}: {exc}") from exc

        try:
            with smtp:
                smtp.sendmail(
                    from_addr=self._config.usuario,
                    to_addrs=list(mensagem.destinatarios),
                    msg=mime.as_string(),
                )
        except smtplib.SMTPException as exc:
            raise EnvioError(f"Falha ao enviar a mensagem: {exc}") from exc

    def enviar_lote(self, mensagens: list[Mensagem]) -> dict[int, Exception]:
        """
        Envia múltiplas mensagens reutilizando a mesma conexão SMTP.

        Retorna um dicionário {índice: exceção} com os erros ocorridos.
        Mensagens enviadas com sucesso não aparecem no retorno.
        """
        erros: dict[int, Exception] = {}

        try:
            smtp = self._conectar()
        except (smtplib.SMTPException, OSError) as exc:
            raise ConexaoError(f"Falha ao conectar em {self._config.host}: {exc}") from exc

        with smtp:
            for idx, mensagem in enumerate(mensagens):
                try:
                    mime = mensagem.montar(self._config.usuario)
                    smtp.sendmail(
                        from_addr=self._config.usuario,
                        to_addrs=list(mensagem.destinatarios),
                        msg=mime.as_string(),
                    )
                except (smtplib.SMTPException, MensageriaError) as exc:
                    erros[idx] = exc

        return erros

    # ------------------------------------------------------------------
    # Métodos internos
    # ------------------------------------------------------------------

    def _conectar(self) -> smtplib.SMTP | smtplib.SMTP_SSL:
        """Cria, autentica e retorna uma conexão SMTP ativa."""
        cfg = self._config

        if cfg.usar_ssl:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(cfg.host, cfg.porta, timeout=cfg.timeout)
        else:
            smtp = smtplib.SMTP(cfg.host, cfg.porta, timeout=cfg.timeout)
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()

        try:
            smtp.login(cfg.usuario, cfg.senha.get_secret_value())
        except smtplib.SMTPAuthenticationError as exc:
            smtp.quit()
            raise ConexaoError("Falha na autenticação: usuário ou senha inválidos.") from exc

        return smtp
