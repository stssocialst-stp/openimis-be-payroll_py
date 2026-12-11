"""
Views REST para gestão de beneficiários via HTTP (Postman / frontend).

Todos os endpoints são ASSÍNCRONOS: devolvem clientMutationId imediatamente,
a operação corre em background via Celery. O frontend faz poll com:

  query { mutationLogs(clientMutationId: "<id>") { edges { node { status error jsonExt } } } }

Status do MutationLog:
  0 = PENDING (a processar)
  1 = ERROR   (falhou — ver campo error)
  2 = SUCCESS (concluído — ver campo jsonExt.output ou jsonExt.backup_file)

Endpoints:
  POST /api/payroll/beneficiarios/backup/    — exporta backup JSON
  POST /api/payroll/beneficiarios/limpar/    — soft-delete com dry-run
  POST /api/payroll/beneficiarios/importar/  — importa Excel (multipart)
  POST /api/payroll/beneficiarios/restore/   — restaura backup JSON (multipart)
  POST /api/payroll/beneficiarios/sincronizar/ — liga os grupos actuais a um programa GROUP
  GET  /api/payroll/beneficiarios/backup/<client_mutation_id>/download/  — descarrega ficheiro
"""
import base64
import logging
import os
import uuid

from django.http import FileResponse, Http404
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from payroll.tasks import (
    backup_beneficiarios_task,
    limpar_beneficiarios_task,
    importar_beneficiarios_task,
    restore_beneficiarios_task,
    sincronizar_beneficiarios_task,
    BACKUP_DIR,
)

logger = logging.getLogger(__name__)


def _require_staff(request):
    if not (request.user and request.user.is_staff):
        return Response(
            {'status': 'error', 'message': 'Acesso restrito a administradores (is_staff=True)'},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _require_import_right(request):
    """Carregar a lista: is_staff ou o direito «Carregar lista de pagamento» (208001), para a DPSSF."""
    from payroll.apps import PayrollConfig

    user = request.user
    if user and (user.is_staff or user.has_perms(PayrollConfig.gql_beneficiarios_import_perms)):
        return None
    return Response(
        {'status': 'error', 'message': 'Sem o direito «Carregar lista de pagamento» (208001)'},
        status=status.HTTP_403_FORBIDDEN,
    )


def _create_mutation_log(label, details=None):
    """Cria MutationLog com status PENDING e devolve o registo."""
    from core.models import MutationLog
    client_mutation_id = str(uuid.uuid4())
    log = MutationLog(
        client_mutation_id=client_mutation_id,
        client_mutation_label=label,
        client_mutation_details=details,
        status=0,
    )
    log.save()
    return log


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def beneficiarios_backup(request):
    """
    Inicia backup assíncrono de todos os beneficiários activos.

    Body JSON (opcional):
      { "payroll_id": "<uuid>" }

    Resposta imediata:
      { "clientMutationId": "...", "status": "pending" }

    Após conclusão (poll em mutationLogs):
      jsonExt.backup_file — nome do ficheiro gerado
    Descarregar:
      GET /api/payroll/beneficiarios/backup/<clientMutationId>/download/
    """
    deny = _require_staff(request)
    if deny:
        return deny

    data = request.data or {}
    payroll_id = data.get('payroll_id')

    log = _create_mutation_log('Backup Beneficiários')
    backup_beneficiarios_task.delay(log.client_mutation_id, payroll_id, request.user.username)

    return Response({
        'clientMutationId': log.client_mutation_id,
        'status': 'pending',
        'message': 'Backup iniciado em background. Monitorize via mutationLogs.',
    }, status=status.HTTP_202_ACCEPTED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def beneficiarios_backup_download(request, client_mutation_id):
    """
    Descarrega o ficheiro de backup gerado pelo task identificado por clientMutationId.
    Só funciona após o MutationLog estar em status=2 (SUCCESS).
    """
    deny = _require_staff(request)
    if deny:
        return deny

    from core.models import MutationLog
    log = MutationLog.objects.filter(client_mutation_id=client_mutation_id).first()
    if not log:
        raise Http404("MutationLog não encontrado")

    if log.status == 0:
        return Response({'status': 'pending', 'message': 'Backup ainda em processamento'},
                        status=status.HTTP_202_ACCEPTED)
    if log.status == 1:
        return Response({'status': 'error', 'message': log.error},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    backup_file = (log.json_ext or {}).get('backup_file')
    if not backup_file:
        raise Http404("Ficheiro de backup não encontrado no MutationLog")

    filepath = os.path.join(BACKUP_DIR, backup_file)
    if not os.path.exists(filepath):
        raise Http404(f"Ficheiro não encontrado no servidor: {backup_file}")

    return FileResponse(
        open(filepath, 'rb'),
        as_attachment=True,
        filename=backup_file,
        content_type='application/json',
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def beneficiarios_limpar(request):
    """
    Inicia soft-delete assíncrono de todos os beneficiários activos.

    Body JSON:
      {
        "dry_run": true,
        "force_skip_financial": false
      }

    Resposta imediata:
      { "clientMutationId": "...", "status": "pending" }

    Após conclusão (poll em mutationLogs):
      jsonExt.output — log do comando
    """
    deny = _require_staff(request)
    if deny:
        return deny

    data = request.data or {}
    username = request.user.username
    dry_run = data.get('dry_run', True)
    force_skip = data.get('force_skip_financial', False)

    label = 'Limpar Beneficiários (dry-run)' if dry_run else 'Limpar Beneficiários'
    log = _create_mutation_log(label)
    limpar_beneficiarios_task.delay(log.client_mutation_id, username, dry_run, force_skip)

    return Response({
        'clientMutationId': log.client_mutation_id,
        'status': 'pending',
        'dry_run': dry_run,
        'message': 'Limpeza iniciada em background. Monitorize via mutationLogs.',
    }, status=status.HTTP_202_ACCEPTED)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def beneficiarios_importar_acesso(request):
    """
    Diz ao frontend se o utilizador pode carregar a lista de pagamento (mostrar o ecrã «Carregar lista»).
    Mesma regra do POST beneficiarios/importar/: is_staff ou o direito 208001.

    Resposta: {"pode_carregar": true|false}
    """
    return Response({'pode_carregar': _require_import_right(request) is None})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def beneficiarios_importar(request):
    """
    Inicia importação assíncrona de beneficiários a partir de Excel.

    Content-Type: multipart/form-data

    Campos do form:
      file              — ficheiro .xlsx (obrigatório)
      dry_run           — true/false (default: false)
      sheet             — nome da sheet (opcional)
      benefit_plan_id   — UUID do BenefitPlan (opcional)
      payroll_id        — UUID do Payroll (opcional)
      benefit_type      — tipo de benefício (default: CASH)
      correcoes         — CSV de correcções DPSSF (opcional): NIA, INDEX_LISTA, NOME, OBITO, SAIDA
      suspender_ausentes — true/false: os agregados activos no programa que não constam da lista saem
                          (exige benefit_plan_id)
      suspensos_esperados — número de agregados que saem, visto na simulação; se for outro, nada é gravado

    Fluxo: simular (dry_run=true), ler o relatório e carregar com o mesmo ficheiro e suspensos_esperados.
    Acesso: is_staff ou o direito 208001.

    Resposta imediata:
      { "clientMutationId": "...", "status": "pending" }

    Após conclusão (poll em mutationLogs):
      jsonExt.output — log do comando com estatísticas
    """
    deny = _require_import_right(request)
    if deny:
        return deny

    excel_file = request.FILES.get('file')
    if not excel_file:
        return Response(
            {'status': 'error', 'message': "Campo 'file' obrigatório (ficheiro .xlsx)"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    username = request.user.username
    dry_run = str(request.data.get('dry_run', 'false')).lower() in ('true', '1', 'yes')
    sheet = request.data.get('sheet') or None
    benefit_plan_id = request.data.get('benefit_plan_id') or None
    payroll_id = request.data.get('payroll_id') or None
    benefit_type = request.data.get('benefit_type', 'CASH')
    suspender_ausentes = str(request.data.get('suspender_ausentes', 'false')).lower() in ('true', '1', 'yes')
    suspensos_esperados = request.data.get('suspensos_esperados')
    if suspensos_esperados in (None, ''):
        suspensos_esperados = None
    else:
        try:
            suspensos_esperados = int(suspensos_esperados)
        except (TypeError, ValueError):
            return Response(
                {'status': 'error', 'message': "'suspensos_esperados' tem de ser um número inteiro"},
                status=status.HTTP_400_BAD_REQUEST,
            )
    if suspender_ausentes and not benefit_plan_id:
        return Response(
            {'status': 'error', 'message': "'suspender_ausentes' exige 'benefit_plan_id'"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if suspensos_esperados is not None and not suspender_ausentes:
        return Response(
            {'status': 'error', 'message': "'suspensos_esperados' exige 'suspender_ausentes'"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    corrections_file = request.FILES.get('correcoes')
    correcoes_b64 = base64.b64encode(corrections_file.read()).decode('ascii') if corrections_file else None

    # O conteúdo segue na mensagem do task: o worker corre noutro container e não vê o /tmp da API
    suffix = os.path.splitext(excel_file.name)[-1] or '.xlsx'
    excel_b64 = base64.b64encode(excel_file.read()).decode('ascii')

    label = 'Importar Beneficiários (dry-run)' if dry_run else 'Importar Beneficiários'
    log = _create_mutation_log(label, details=excel_file.name)
    importar_beneficiarios_task.delay(
        log.client_mutation_id, excel_b64, username,
        dry_run, sheet, benefit_plan_id, payroll_id, benefit_type, suffix,
        correcoes_b64=correcoes_b64, suspender_ausentes=suspender_ausentes,
        suspensos_esperados=suspensos_esperados,
    )

    return Response({
        'clientMutationId': log.client_mutation_id,
        'status': 'pending',
        'dry_run': dry_run,
        'message': 'Importação iniciada em background. Monitorize via mutationLogs.',
    }, status=status.HTTP_202_ACCEPTED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def beneficiarios_restore(request):
    """
    Inicia restauro assíncrono a partir de ficheiro JSON de backup.

    Content-Type: multipart/form-data

    Campos do form:
      file          — ficheiro .json de backup (obrigatório)
      dry_run       — true/false (default: true)
      skip_phases   — fases a ignorar separadas por vírgula

    Resposta imediata:
      { "clientMutationId": "...", "status": "pending" }

    Após conclusão (poll em mutationLogs):
      jsonExt.output — log do comando
    """
    deny = _require_staff(request)
    if deny:
        return deny

    backup_file = request.FILES.get('file')
    if not backup_file:
        return Response(
            {'status': 'error', 'message': "Campo 'file' obrigatório (ficheiro .json de backup)"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    username = request.user.username
    dry_run = str(request.data.get('dry_run', 'true')).lower() in ('true', '1', 'yes')
    skip_phases_raw = request.data.get('skip_phases', '')
    skip_phases = [p.strip() for p in skip_phases_raw.split(',') if p.strip()] if skip_phases_raw else []

    backup_b64 = base64.b64encode(backup_file.read()).decode('ascii')

    label = 'Restore Beneficiários (dry-run)' if dry_run else 'Restore Beneficiários'
    log = _create_mutation_log(label)
    restore_beneficiarios_task.delay(log.client_mutation_id, backup_b64, username, dry_run, skip_phases)

    return Response({
        'clientMutationId': log.client_mutation_id,
        'status': 'pending',
        'dry_run': dry_run,
        'message': 'Restore iniciado em background. Monitorize via mutationLogs.',
    }, status=status.HTTP_202_ACCEPTED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def beneficiarios_sincronizar(request):
    """
    Inicia sincronização assíncrona dos GroupBeneficiary de um programa GROUP
    (comando reconstruir_heads_grupo): remove os que ficaram sem HEAD activo e
    cria os que faltam para os grupos com HEAD activo.

    Body JSON ou form:
      benefit_plan  — UUID do BenefitPlan (obrigatório)
      dry_run       — true/false (default: false)

    Resposta imediata:
      { "clientMutationId": "...", "status": "pending" }

    Após conclusão (poll em mutationLogs):
      jsonExt.output — log do comando
    """
    deny = _require_staff(request)
    if deny:
        return deny

    from social_protection.models import BenefitPlan

    benefit_plan_id = request.data.get('benefit_plan')
    if not benefit_plan_id:
        return Response(
            {'status': 'error', 'message': "Campo 'benefit_plan' obrigatório"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        benefit_plan = BenefitPlan.objects.filter(id=benefit_plan_id, is_deleted=False).first()
    except Exception:
        benefit_plan = None
    if not benefit_plan:
        return Response(
            {'status': 'error', 'message': f"Programa não encontrado: {benefit_plan_id}"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if benefit_plan.type != BenefitPlan.BenefitPlanType.GROUP_TYPE:
        return Response(
            {'status': 'error', 'message': 'A sincronização só se aplica a programas do tipo GROUP'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    dry_run = str(request.data.get('dry_run', 'false')).lower() in ('true', '1', 'yes')

    label = 'Sincronizar Beneficiários (dry-run)' if dry_run else 'Sincronizar Beneficiários'
    log = _create_mutation_log(label, details=benefit_plan.code)
    sincronizar_beneficiarios_task.delay(
        log.client_mutation_id, benefit_plan.code, request.user.username, dry_run,
    )

    return Response({
        'clientMutationId': log.client_mutation_id,
        'status': 'pending',
        'dry_run': dry_run,
        'message': 'Sincronização iniciada em background. Monitorize via mutationLogs.',
    }, status=status.HTTP_202_ACCEPTED)
