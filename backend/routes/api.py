from flask import Blueprint, request, jsonify
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal
import uuid
import tempfile
import os
import boto3
from utils.aws import (
    tabela_funcionarios, tabela_registros, enviar_s3, reconhecer_funcionario,
    rekognition, BUCKET, COLLECTION, REGIAO, tabela_usuarioempresa, tabela_configuracoes,
    _resize_for_rekognition, generate_presigned_url,
)
from functools import wraps
from utils.auth import verify_token
from werkzeug.security import check_password_hash
import jwt
from flask import current_app
from boto3.dynamodb.conditions import Attr, Key
from services.overtime import calculate_overtime, format_minutes_to_time
from utils.schedule_settings import resolve_early_entry_overtime, resolve_interval_automatico
from utils.geolocation import validar_localizacao, formatar_distancia
from services.declaracao import (
    MAX_DECLARACOES_DIA, TIPO_DECLARACAO, declaracoes_ativas, intervalo_declaracao, is_declaracao, validar_periodo,
)
from services.batch_records import (
    DIAS_SEMANA_PT, MAX_DIAS_LOTE, tipos_para_batidas, validar_batidas,
)
import unicodedata
import re
from utils.logger import setup_logger
from utils.response_utils import sanitize_employee, sanitize_employees
from services.audit_service import log_event as _log_audit
from utils.registro_normalizer import (
    extrair_employee_id as _norm_emp,
    extrair_data_hora as _norm_dh,
    para_iso_date as _norm_date,
    filtrar_registros as _norm_filtrar,
    agrupar_por_employee_data as _norm_agrupar,
)
from utils.schedule import (
    build_pt_schedule_from_legacy,
    build_weekly_from_legacy,
    get_first_active_times,
    get_schedule_for_date,
    normalize_preset_schedule,
    pt_schedule_to_weekly,
)

s3 = boto3.client('s3', region_name=REGIAO)

routes = Blueprint('routes', __name__)

logger = setup_logger()


def _viewer_readonly(payload: dict):
    """Retorna 403 se o usuário é VIEWER (somente leitura)."""
    if (payload.get('role') or 'OWNER') == 'VIEWER':
        return jsonify({'error': 'Permissão negada: perfil viewer é somente leitura'}), 403
    return None


# Função para normalizar string removendo acentos e caracteres especiais
def normalizar_string(texto):
    """
    Remove acentos e caracteres especiais, mantendo apenas letras, números, underscore e hífen.
    Usado para criar IDs compatíveis com AWS Rekognition.
    """
    if not texto:
        return texto
    # Normalizar unicode (decompor caracteres acentuados)
    nfkd = unicodedata.normalize('NFKD', texto)
    # Remover acentos
    sem_acento = ''.join([c for c in nfkd if not unicodedata.combining(c)])
    # Manter apenas caracteres permitidos: a-zA-Z0-9_.-
    limpo = re.sub(r'[^a-zA-Z0-9_.\-]', '_', sem_acento)
    return limpo

def _emp_tem_intervalo(funcionario):
    """Verifica de forma robusta se o funcionário tem intervalo_emp definido (> 0).
    Cobre edge cases: None, '', '0', 'None', 'null', False, Decimal(0), 0.
    Retorna (bool, int) - se tem intervalo e o valor numérico.
    """
    val = funcionario.get('intervalo_emp') if isinstance(funcionario, dict) else None
    try:
        num = int(val) if val is not None and str(val).strip() not in ('', 'None', 'null', 'false', 'False') else 0
    except (ValueError, TypeError):
        num = 0
    return num > 0, num


def _get_company_presets(company_id: str):
    try:
        response = tabela_configuracoes.get_item(Key={'company_id': company_id})
        config_item = response.get('Item', {})
        presets = config_item.get('horarios_preset', [])
        if not isinstance(presets, list):
            return []
        return [normalize_preset_schedule(p) for p in presets]
    except Exception as e:
        print(f"[PRESET] Erro ao buscar presets: {e}")
        return []


def _find_preset_by_name(presets, name: str):
    return next((p for p in presets if p.get('nome') == name), None)


def _apply_preset_to_employee(employee_item: dict, preset: dict):
    if not preset:
        return
    preset = normalize_preset_schedule(preset)
    horarios = preset.get('horarios') or {}
    weekly = pt_schedule_to_weekly(horarios)
    if weekly:
        employee_item['custom_schedule'] = weekly
    entrada, saida = get_first_active_times(horarios)
    if entrada and saida:
        employee_item['horario_entrada'] = entrada
        employee_item['horario_saida'] = saida
    employee_item['pred_hora'] = preset.get('nome')

# CORS configurado globalmente no app.py

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        # OPTIONS requests pass through without token validation (CORS preflight)
        if request.method == 'OPTIONS':
            # Call function with None payload for OPTIONS
            return ('', 200)
        
        token = None
        # O token pode vir no header Authorization: Bearer <token>
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            if auth_header.startswith('Bearer '):
                token = auth_header.split(' ')[1]
        if not token:
            return jsonify({'error': 'Token ausente'}), 401
        payload = verify_token(token)
        if not payload:
            return jsonify({'error': 'Token inválido'}), 401
        return f(payload, *args, **kwargs)
    return decorated

@routes.route('/', methods=['GET', 'OPTIONS'])
def health():
    return 'OK', 200


@routes.route('/foto', methods=['GET', 'OPTIONS'])
@token_required
def get_presigned_foto(payload):
    """Gera URL temporária (1h) para uma foto de funcionário no S3.

    Query param: key — S3 object key ou URL pública completa.
    Retorna: { url: '...' }
    """
    if request.method == 'OPTIONS':
        return '', 200
    from utils.aws import generate_presigned_url, extract_s3_key_from_url
    raw = request.args.get('key', '').strip()
    if not raw:
        return jsonify({'error': 'Parâmetro key obrigatório'}), 400
    # Aceitar tanto key direta quanto URL pública completa
    key = extract_s3_key_from_url(raw) if 'amazonaws.com' in raw else raw
    if not key:
        return jsonify({'error': 'key inválida'}), 400
    # Validar que a key pertence ao company_id do token (isolamento)
    company_id = payload.get('company_id', '')
    if company_id and not key.startswith(company_id + '/'):
        return jsonify({'error': 'Acesso negado'}), 403
    url = generate_presigned_url(key, expiration_seconds=3600)
    if not url:
        return jsonify({'error': 'Não foi possível gerar URL'}), 500
    return jsonify({'url': url})

@routes.route('/registros/<registro_id>/invalidar', methods=['PUT', 'OPTIONS'])
def invalidar_registro(registro_id):
    """Invalida um registro de ponto (soft delete). Requer justificativa."""
    # Tratar OPTIONS primeiro (CORS preflight)
    if request.method == 'OPTIONS':
        return '', 200
    
    try:
        # O registro_id vem do frontend, mas agora precisamos do company_id também
        # Tentar extrair do token
        token = None
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            if auth_header.startswith('Bearer '):
                token = auth_header.split(' ')[1]
        
        if not token:
            return jsonify({'error': 'Token ausente'}), 401
        
        payload = verify_token(token)
        if not payload:
            return jsonify({'error': 'Token inválido'}), 401

        if (payload.get('role') or 'OWNER') == 'VIEWER':
            return jsonify({'error': 'Permissão negada: perfil viewer é somente leitura'}), 403

        company_id = payload.get('company_id')

        if not company_id:
            return jsonify({'error': 'Company ID não encontrado no token'}), 400

        # Justificativa obrigatória
        data = request.get_json() or {}
        justificativa = (data.get('justificativa') or '').strip()
        if not justificativa:
            return jsonify({'error': 'Justificativa é obrigatória para invalidar um registro'}), 400
        
        try:
            # Extrair composite_key do registro_id
            # Formatos possíveis:
            # 1. company_id_employee_id#date_time
            # 2. company_id_employee_id_timestamp
            composite_key = None
            if '_' not in registro_id:
                print(f"[DELETE REGISTRO] Formato de registro_id inválido: {registro_id}")
                return jsonify({'error': 'Formato de registro_id inválido'}), 400
            parts = registro_id.split('_')
            if len(parts) < 2:
                print(f"[DELETE REGISTRO] Não foi possível extrair company_id de: {registro_id}")
                return jsonify({'error': 'Formato de registro_id inválido'}), 400
            extracted_company_id = parts[0]
            remaining = '_'.join(parts[1:])
            # Se tem #, já é o formato novo
            if '#' in remaining:
                composite_key = remaining
            else:
                # Buscar registro que começa com remaining#
                response = tabela_registros.query(
                    KeyConditionExpression=Key('company_id').eq(company_id) & Key('employee_id#date_time').begins_with(f"{remaining}#")
                )
                items = response.get('Items', [])
                if not items:
                    print(f"[DELETE REGISTRO] Nenhum registro encontrado começando com {remaining}#")
                    return jsonify({'error': 'Registro não encontrado'}), 404
                composite_key = items[0].get('employee_id#date_time', None)
            if not composite_key:
                return jsonify({'error': 'Chave do registro não encontrada'}), 400
            # Validar se o company_id extraído corresponde ao do token
            if extracted_company_id != company_id:
                print(f"[DELETE REGISTRO] Company ID não corresponde: {extracted_company_id} != {company_id}")
                return jsonify({'error': 'Acesso negado'}), 403
            # Verificar se o registro existe antes de invalidar
            verify_response = tabela_registros.get_item(Key={
                'company_id': company_id,
                'employee_id#date_time': composite_key
            })
            if 'Item' not in verify_response:
                print(f"[INVALIDAR REGISTRO] ERRO: Registro nao encontrado no DynamoDB")
                return jsonify({'error': 'Registro não encontrado'}), 404
            
            registro_atual = verify_response['Item']
            status_atual = registro_atual.get('status', 'ATIVO')
            if status_atual == 'INVALIDADO':
                return jsonify({'error': 'Registro já está invalidado'}), 400
            
            # Atualizar status para INVALIDADO (soft delete)
            tabela_registros.update_item(
                Key={
                    'company_id': company_id,
                    'employee_id#date_time': composite_key
                },
                UpdateExpression='SET #status = :status, justificativa = :justificativa, invalidado_em = :now, invalidado_por = :user',
                ExpressionAttributeNames={'#status': 'status'},
                ExpressionAttributeValues={
                    ':status': 'INVALIDADO',
                    ':justificativa': justificativa,
                    ':now': datetime.now().isoformat(),
                    ':user': payload.get('usuario_id', payload.get('email', 'admin'))
                }
            )
            print(f"[INVALIDAR REGISTRO] OK: Registro invalidado. Justificativa: {justificativa}")
            _log_audit(
                company_id=company_id,
                user_id=payload.get('usuario_id', payload.get('email', '')),
                user_name=payload.get('user_name', payload.get('usuario_id', '')),
                entity='RECORD', entity_id=registro_id, action='INVALIDATE',
                before={'status': status_atual, 'data_hora': registro_atual.get('data_hora'), 'type': registro_atual.get('type', registro_atual.get('tipo', ''))},
                after={'status': 'INVALIDADO', 'justificativa': justificativa},
                request=request,
                employee_id=registro_atual.get('employee_id', ''),
                employee_name=registro_atual.get('funcionario_nome', ''),
                reason=justificativa,
            )
            return jsonify({'success': True, 'message': 'Registro invalidado com sucesso'}), 200
        except Exception:
            import traceback
            traceback.print_exc()
            return jsonify({'error': 'Erro ao invalidar registro'}), 500

    except Exception as e:
        print(f"Erro ao invalidar registro: {str(e)}")
        return jsonify({'error': 'Erro ao invalidar registro'}), 500


# Removido em 2026-05: bloco de ~310 linhas de código morto (unreachable após
# o return acima) que replicava um antigo registrar_ponto_facial com
# tabela_funcionarios.scan(Attr('id').eq(funcionario_id)) sem filtro de
# company_id (cross-tenant). Era um trap em refactors futuros. Fluxo facial
# canônico vive em routes/facial.py — tenant-aware.


def obter_funcionario(payload, funcionario_id):
    try:
        empresa_id = payload.get('company_id')
        
        if not empresa_id:
            return jsonify({'error': 'Company ID não encontrado no token'}), 400
        
        # Query usando composite key (company_id + id)
        try:
            response = tabela_funcionarios.get_item(Key={
                'company_id': empresa_id,
                'id': funcionario_id
            })
            funcionario = response.get('Item')
        except Exception as e:
            print(f"[GET] Erro ao buscar funcionário: {str(e)}")
            # Fallback: scan
            response = tabela_funcionarios.scan(
                FilterExpression=Attr('id').eq(funcionario_id) & Attr('company_id').eq(empresa_id)
            )
            items = response.get('Items', [])
            funcionario = items[0] if items else None
        
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404
        
        # Verificar se funcionário está ativo
        is_active = funcionario.get('is_active', funcionario.get('ativo', True))
        if not is_active:
            return jsonify({'error': 'Funcionário inativo'}), 404

        return jsonify(sanitize_employee(funcionario, generate_foto_url=True))
    except Exception as e:
        print(f"[GET] Erro geral: {str(e)}")
        return jsonify({'error': str(e)}), 500

@routes.route('/funcionarios/<funcionario_id>', methods=['GET'])
@token_required
def buscar_funcionario(payload, funcionario_id):
    empresa_id = payload.get('company_id')
    if not empresa_id:
        return jsonify({'error': 'Company ID não encontrado no token'}), 400
    try:
        resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': funcionario_id})
        item = resp.get('Item')
        if not item:
            return jsonify({'error': 'Funcionário não encontrado'}), 404
        return jsonify(sanitize_employee(item, generate_foto_url=True))
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@routes.route('/funcionarios/<funcionario_id>', methods=['PUT'])
@token_required
def atualizar_funcionario(payload, funcionario_id):
    _v = _viewer_readonly(payload)
    if _v: return _v
    try:
        empresa_id = payload.get('company_id')

        if not empresa_id:
            return jsonify({'error': 'Company ID não encontrado no token'}), 400
        

        # Buscar funcionário usando composite key
        try:
            response = tabela_funcionarios.get_item(Key={
                'company_id': empresa_id,
                'id': funcionario_id
            })
            funcionario = response.get('Item')
        except Exception as e:
            print(f"[PUT] Erro ao buscar funcionário: {str(e)}")
            # Fallback: scan
            response = tabela_funcionarios.scan(
                FilterExpression=Attr('id').eq(funcionario_id) & Attr('company_id').eq(empresa_id)
            )
            items = response.get('Items', [])
            funcionario = items[0] if items else None
        
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404
        
        # Corrigir: ler nome/cargo de request.form (FormData)
        nome = request.form.get('nome')
        cargo = request.form.get('cargo')
        login = request.form.get('login')
        senha = request.form.get('senha')
        horario_entrada = request.form.get('horario_entrada')  # Novo: horário de entrada
        horario_saida = request.form.get('horario_saida')  # Novo: horário de saída
        nome_horario = request.form.get('nome_horario')  # Nome do horário pré-definido
        tipo_horario = request.form.get('tipo_horario')
        horarios_json_str = request.form.get('horarios_json')  # Horários por dia em JSON (DiaSemana format)
        home_office = request.form.get('home_office', 'false').lower() == 'true'
        data_admissao = request.form.get('data_admissao')  # YYYY-MM-DD, opcional
        vigencia_modo = request.form.get('vigencia_modo', 'retroativo')  # 'retroativo' ou 'futuro'
        vigencia_data = request.form.get('vigencia_data')  # YYYY-MM-DD, obrigatório se modo == 'futuro'

        if not nome or not cargo:
            return jsonify({'error': 'Nome e cargo são obrigatórios'}), 400

        # Login de funcionário
        
        # Hash da senha se fornecida
        if senha and senha.strip():
            from utils.auth import hash_password
            senha_hash = hash_password(senha)
            funcionario['senha_hash'] = senha_hash
            print(f"[PUT] Nova senha definida para funcionário {funcionario_id}")
            
        # Atualizar foto se fornecida
        if 'foto' in request.files:
            foto = request.files['foto']
            temp_path = os.path.join(tempfile.gettempdir(), f"temp_{uuid.uuid4().hex}.jpg")
            foto.save(temp_path)

            # 1) Indexar a NOVA foto primeiro. Só apagamos a face antiga depois de
            #    confirmar que a nova entrou na collection — caso contrário o
            #    funcionário ficaria sem nenhuma face cadastrada (nunca mais seria
            #    reconhecido) e o erro passaria despercebido.
            face_id = None
            index_error = None
            if rekognition:
                with open(temp_path, 'rb') as image:
                    _atu_raw = image.read()
                try:
                    rekognition_response = rekognition.index_faces(
                        CollectionId=COLLECTION,
                        Image={'Bytes': _resize_for_rekognition(_atu_raw)},
                        ExternalImageId=f"{empresa_id}_{funcionario_id}",
                        MaxFaces=1,
                        QualityFilter="AUTO",
                        DetectionAttributes=["ALL"]
                    )
                    records = rekognition_response.get('FaceRecords', [])
                    if records:
                        face_id = records[0].get('Face', {}).get('FaceId')
                    else:
                        # QualityFilter="AUTO" rejeitou a foto (rosto não detectado
                        # com confiança suficiente): provavelmente iluminação, ângulo
                        # ou foco ruins.
                        index_error = 'baixa_qualidade'
                except Exception as rek_err:
                    print(f"[PUT] Rekognition indexing falhou: {rek_err}")
                    index_error = 'erro_rekognition'

                if index_error:
                    os.remove(temp_path)
                    return jsonify({
                        'error': (
                            'Não foi possível cadastrar o rosto nesta foto. '
                            'Verifique se o rosto está bem iluminado, de frente '
                            'para a câmera e sem obstruções, e tente novamente.'
                        ),
                        'motivo': index_error,
                    }), 400

            # 2) Só agora apagamos a face antiga (se existir), com a nova já indexada.
            if 'face_id' in funcionario and rekognition and face_id:
                try:
                    rekognition.delete_faces(
                        CollectionId=COLLECTION,
                        FaceIds=[funcionario['face_id']]
                    )
                except Exception as e:
                    print(f"Aviso: falha ao deletar face anterior: {e}")

            # Upload into company folder
            foto_s3_key = enviar_s3(temp_path, f"funcionarios/{funcionario_id}.jpg", empresa_id)
            foto_url = generate_presigned_url(foto_s3_key, expiration_seconds=300)
            os.remove(temp_path)
            funcionario['foto_s3_key'] = foto_s3_key
            funcionario.pop('foto_url', None)
            if face_id:
                funcionario['face_id'] = face_id

        funcionario['nome'] = nome
        funcionario['cargo'] = cargo

        # Data de admissão: opcional. Ausente no form = não altera; string vazia
        # explícita = remove (funcionário volta a não ter data de admissão,
        # comportamento igual ao de antes desta funcionalidade existir).
        if data_admissao is not None:
            if data_admissao.strip():
                funcionario['data_admissao'] = data_admissao.strip()[:10]
            else:
                funcionario.pop('data_admissao', None)

        # Atualizar login se fornecido
        if login and login.strip():
            funcionario['login'] = login.strip()
        elif login == '':  # Se enviou string vazia, remover login
            funcionario.pop('login', None)
            funcionario.pop('senha_hash', None)  # Remover senha também
        
        # Atualizar horários se fornecidos
        if horario_entrada:
            funcionario['horario_entrada'] = horario_entrada
        if horario_saida:
            funcionario['horario_saida'] = horario_saida
        
        # Atualizar home_office
        funcionario['home_office'] = home_office

        # Atualizar intervalo personalizado (legado)
        ip_val = request.form.get('intervalo_personalizado')
        if ip_val is not None:
            intervalo_personalizado = ip_val.lower() == 'true'
            funcionario['intervalo_personalizado'] = intervalo_personalizado
            if intervalo_personalizado:
                emp_val = request.form.get('intervalo_emp')
                try:
                    funcionario['intervalo_emp'] = int(emp_val) if emp_val else None
                except Exception:
                    funcionario['intervalo_emp'] = None

        # Novo campo: intervalo_padrao_minutos (0 é válido = sem intervalo)
        # Vazio/ausente ou 'empresa' = usar configuração da empresa (remove override).
        ipm_val = request.form.get('intervalo_padrao_minutos')
        if ipm_val is not None:
            if ipm_val.strip() == '' or ipm_val.strip().lower() == 'empresa':
                funcionario.pop('intervalo_padrao_minutos', None)
            else:
                try:
                    funcionario['intervalo_padrao_minutos'] = int(ipm_val)
                except Exception:
                    pass

        # Configuração individual de jornada: entrada antecipada como hora extra.
        # Tri-estado: '' ou 'empresa' → usar config da empresa (remove override).
        eeo_val = request.form.get('early_entry_overtime')
        if eeo_val is not None:
            if eeo_val.strip() == '' or eeo_val.strip().lower() == 'empresa':
                funcionario.pop('early_entry_overtime', None)
            else:
                funcionario['early_entry_overtime'] = eeo_val.strip().lower() == 'true'

        # Modo do intervalo: manual (exige registro de saída/volta) ou automático
        # (desconta sozinho). '' ou 'empresa' → usar config da empresa (remove override).
        ia_val = request.form.get('intervalo_automatico')
        if ia_val is not None:
            if ia_val.strip() == '' or ia_val.strip().lower() == 'empresa':
                funcionario.pop('intervalo_automatico', None)
            else:
                funcionario['intervalo_automatico'] = ia_val.strip().lower() == 'true'

        # Horas fora da jornada contadas à parte (horista em alguns períodos)
        sha_val = request.form.get('separar_horas_avulsas')
        if sha_val is not None:
            funcionario['separar_horas_avulsas'] = sha_val.strip().lower() == 'true'

        # Snapshot do horário vigente antes de aplicar as mudanças abaixo — usado
        # para preservar o cálculo dos dias antigos quando vigencia_modo == 'futuro'.
        horario_antigo = {
            'custom_schedule': funcionario.get('custom_schedule'),
            'horario_entrada': funcionario.get('horario_entrada'),
            'horario_saida': funcionario.get('horario_saida'),
        }

        # Aplicar regras de horário por dia
        if tipo_horario == 'variavel':
            funcionario.pop('horario_entrada', None)
            funcionario.pop('horario_saida', None)
            funcionario.pop('pred_hora', None)
            funcionario.pop('custom_schedule', None)
        else:
            presets = _get_company_presets(empresa_id)
            # Usar apenas nome_horario explícito (nunca cargo como fallback)
            preset = _find_preset_by_name(presets, nome_horario) if nome_horario else None
            if preset:
                _apply_preset_to_employee(funcionario, preset)
            elif horarios_json_str:
                # Horários personalizados por dia enviados pelo frontend (formato DiaSemana)
                try:
                    import json as _json
                    horarios_dict = _json.loads(horarios_json_str)
                    weekly = pt_schedule_to_weekly(horarios_dict)
                    if weekly:
                        funcionario['custom_schedule'] = weekly
                    entrada_calc, saida_calc = get_first_active_times(horarios_dict)
                    if entrada_calc:
                        funcionario['horario_entrada'] = entrada_calc
                    if saida_calc:
                        funcionario['horario_saida'] = saida_calc
                    if nome_horario:
                        funcionario['pred_hora'] = nome_horario
                    else:
                        funcionario.pop('pred_hora', None)
                except Exception as e:
                    print(f"[PUT] Erro ao processar horarios_json: {e}")
            elif horario_entrada and horario_saida:
                funcionario['custom_schedule'] = build_weekly_from_legacy(horario_entrada, horario_saida)
                if nome_horario:
                    funcionario['pred_hora'] = nome_horario
                else:
                    funcionario.pop('pred_hora', None)
            else:
                # Manter horário existente; apenas atualizar nome se fornecido
                if nome_horario:
                    funcionario['pred_hora'] = nome_horario

        # Vigência: se o horário mudou e o admin pediu para valer só a partir de
        # uma data futura, guarda o horário antigo em schedule_history com o
        # limite de até quando ele vale — dias anteriores a essa data continuam
        # sendo calculados com o horário antigo (ver utils/schedule.py).
        horario_mudou = (
            horario_antigo['custom_schedule'] != funcionario.get('custom_schedule')
            or horario_antigo['horario_entrada'] != funcionario.get('horario_entrada')
            or horario_antigo['horario_saida'] != funcionario.get('horario_saida')
        )
        if horario_mudou and vigencia_modo == 'futuro' and vigencia_data:
            historico = funcionario.get('schedule_history') or []
            historico.append({
                'effective_until': vigencia_data,
                'custom_schedule': horario_antigo['custom_schedule'],
                'horario_entrada': horario_antigo['horario_entrada'],
                'horario_saida': horario_antigo['horario_saida'],
            })
            funcionario['schedule_history'] = historico

        tabela_funcionarios.put_item(Item=funcionario)
        return jsonify({'message': 'Funcionário atualizado com sucesso!'}), 200
    except Exception as e:
        print(f"Erro ao atualizar funcionário: {str(e)}")
        return jsonify({'error': 'Erro ao atualizar funcionário'}), 500

@routes.route('/funcionarios/<funcionario_id>/foto', methods=['PUT'])
@token_required
def atualizar_foto_funcionario(payload, funcionario_id):
    # Posse: um funcionário só pode recadastrar a própria foto. Tokens de
    # empresa/RH (payload sem tipo=='funcionario') seguem liberados a trocar
    # a foto de qualquer funcionário da própria empresa, como já era.
    if payload.get('tipo') == 'funcionario' and payload.get('funcionario_id') != funcionario_id:
        return jsonify({'error': 'Você só pode alterar a própria foto.'}), 403

    if 'foto' not in request.files:
        return jsonify({"error": "Nenhuma foto enviada"}), 400
    foto = request.files['foto']
    temp_path = os.path.join(tempfile.gettempdir(), f"temp_{uuid.uuid4().hex}.jpg")
    foto.save(temp_path)
    try:
        empresa_id = payload.get('company_id')
        
        if not empresa_id:
            return jsonify({'error': 'Company ID não encontrado no token'}), 400
        
        # Buscar funcionário usando composite key
        try:
            response = tabela_funcionarios.get_item(Key={
                'company_id': empresa_id,
                'id': funcionario_id
            })
            funcionario = response.get('Item')
        except Exception as e:
            print(f"[PUT FOTO] Erro ao buscar funcionário: {str(e)}")
            # Fallback: scan
            response = tabela_funcionarios.scan(
                FilterExpression=Attr('id').eq(funcionario_id) & Attr('company_id').eq(empresa_id)
            )
            items = response.get('Items', [])
            funcionario = items[0] if items else None
        
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404

        # 1) Indexar a NOVA foto primeiro. Só apagamos a face antiga depois de
        #    confirmar que a nova entrou na collection — do contrário o
        #    funcionário fica sem nenhuma face cadastrada e ninguém percebe.
        face_id = None
        index_error = None
        if rekognition:
            try:
                with open(temp_path, 'rb') as _f:
                    _raw = _f.read()
                rekognition_response = rekognition.index_faces(
                    CollectionId=COLLECTION,
                    Image={'Bytes': _resize_for_rekognition(_raw)},
                    ExternalImageId=f"{empresa_id}_{funcionario_id}",
                    MaxFaces=1,
                    QualityFilter="AUTO",
                )
                records = rekognition_response.get('FaceRecords', [])
                if records:
                    face_id = records[0].get('Face', {}).get('FaceId')
                else:
                    index_error = 'baixa_qualidade'
            except Exception as rek_e:
                print(f"[PUT FOTO dedicado] Rekognition falhou: {rek_e}")
                index_error = 'erro_rekognition'

            if index_error:
                return jsonify({
                    'error': (
                        'Não foi possível cadastrar o rosto nesta foto. '
                        'Verifique se o rosto está bem iluminado, de frente '
                        'para a câmera e sem obstruções, e tente novamente.'
                    ),
                    'motivo': index_error,
                }), 400

        # 2) Só agora apagamos a face antiga (se existir), com a nova já indexada.
        face_id_antigo = funcionario.get('face_id')
        if rekognition and face_id_antigo and face_id:
            try:
                rekognition.delete_faces(CollectionId=COLLECTION, FaceIds=[face_id_antigo])
                print(f"[PUT FOTO] Face anterior removida: {face_id_antigo}")
            except Exception as e:
                print(f"[PUT FOTO] Aviso: falha ao deletar face anterior: {e}")

        foto_nome = f"funcionarios/{funcionario_id}.jpg"
        foto_s3_key = enviar_s3(temp_path, foto_nome, empresa_id)
        foto_url = generate_presigned_url(foto_s3_key, expiration_seconds=300)

        if face_id:
            tabela_funcionarios.update_item(
                Key={'company_id': empresa_id, 'id': funcionario_id},
                UpdateExpression='SET foto_s3_key = :key, face_id = :fid REMOVE foto_url',
                ExpressionAttributeValues={':key': foto_s3_key, ':fid': face_id}
            )
        else:
            tabela_funcionarios.update_item(
                Key={'company_id': empresa_id, 'id': funcionario_id},
                UpdateExpression='SET foto_s3_key = :key REMOVE foto_url',
                ExpressionAttributeValues={':key': foto_s3_key}
            )
        return jsonify({"success": True, "foto_url": foto_url})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        os.remove(temp_path)

@routes.route('/funcionarios/<funcionario_id>', methods=['DELETE'])
def excluir_funcionario(funcionario_id):
    try:
        # Recuperar token do header
        token = None
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            if auth_header.startswith('Bearer '):
                token = auth_header.split(' ')[1]

        if not token:
            return jsonify({'error': 'Token ausente'}), 401

        # Validar token
        payload = verify_token(token)
        if not payload:
            return jsonify({'error': 'Token inválido'}), 401

        if (payload.get('role') or 'OWNER') == 'VIEWER':
            return jsonify({'error': 'Permissão negada: perfil viewer é somente leitura'}), 403

        empresa_id = payload.get('company_id')

        if not empresa_id:
            return jsonify({'error': 'Company ID não encontrado no token'}), 400

        # Buscar funcionário usando composite key (company_id + id)
        try:
            response = tabela_funcionarios.get_item(Key={
                'company_id': empresa_id,
                'id': funcionario_id
            })
            funcionario = response.get('Item')
        except Exception as e:
            print(f"[DELETE] Erro ao buscar funcionário: {str(e)}")
            # Fallback: tentar scan se get_item falhar
            response = tabela_funcionarios.scan(
                FilterExpression=Attr('id').eq(funcionario_id) & Attr('company_id').eq(empresa_id)
            )
            items = response.get('Items', [])
            funcionario = items[0] if items else None

        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404

        # EXCLUSÃO LÓGICA: marcar como inativo ao invés de deletar
        from datetime import datetime
        
        # Remover face do Rekognition usando face_id armazenado — evita list_faces (caro)
        try:
            face_id_para_deletar = funcionario.get('face_id')
            if face_id_para_deletar and rekognition:
                rekognition.delete_faces(CollectionId=COLLECTION, FaceIds=[face_id_para_deletar])
                print(f"[DELETE] Face removida do Rekognition: {face_id_para_deletar}")
            else:
                print(f"[DELETE] face_id não encontrado no registro — face não removida do Rekognition")
        except Exception as e:
            print(f"[DELETE] Erro ao excluir face no Rekognition: {str(e)}")

        # Atualizar funcionário com exclusão lógica
        try:
            # Timestamp atual
            deleted_timestamp = datetime.now(ZoneInfo('America/Sao_Paulo')).isoformat()
            
            # Campos para remover (LGPD)
            updates = {
                'is_active': False,
                'ativo': False,
                'deleted_at': deleted_timestamp,
                'senha_hash': None,  # Remover senha
                'login': None,  # Remover login
                'foto_url': None,  # Remover URL da foto
                'foto_s3_key': None  # Remover chave S3
            }
            
            # Construir UpdateExpression
            update_expr = "SET "
            expr_attr_values = {}
            expr_attr_names = {}
            
            for i, (key, value) in enumerate(updates.items()):
                attr_name = f"#{key}"
                attr_value = f":val{i}"
                
                if i > 0:
                    update_expr += ", "
                
                update_expr += f"{attr_name} = {attr_value}"
                expr_attr_names[attr_name] = key
                expr_attr_values[attr_value] = value if value is not None else ""
            
            # Atualizar registro
            tabela_funcionarios.update_item(
                Key={
                    'company_id': empresa_id,
                    'id': funcionario_id
                },
                UpdateExpression=update_expr,
                ExpressionAttributeNames=expr_attr_names,
                ExpressionAttributeValues=expr_attr_values
            )
            
            print(f"[DELETE] Funcionário marcado como inativo (exclusão lógica): {funcionario_id}")
            print(f"[DELETE] Data da exclusão: {deleted_timestamp}")
            print(f"[INFO] Registros históricos (TimeRecords, DailySummary, MonthlySummary) foram mantidos")
            
        except Exception as e:
            print(f"[DELETE] Erro ao fazer exclusão lógica: {str(e)}")
            raise

        return jsonify({
            'message': 'Funcionário excluído com sucesso',
            'info': 'Exclusão lógica realizada. Registros históricos foram mantidos.'
        }), 200

    except Exception as e:
        print(f"Erro ao excluir funcionário: {str(e)}")
        return jsonify({'error': 'Erro ao excluir funcionário'}), 500

@routes.route('/cadastrar_funcionario', methods=['POST'])
@token_required
def cadastrar_funcionario(payload):
    _v = _viewer_readonly(payload)
    if _v: return _v
    try:
        # Suportar tanto FormData (com foto) quanto JSON (sem foto para testes)
        if request.content_type and 'application/json' in request.content_type:
            # Modo JSON (sem foto - para testes)
            data = request.get_json()
            nome = data.get('nome')
            cargo = data.get('cargo')
            cpf = data.get('cpf')
            data_admissao = data.get('data_admissao')
            horario_entrada = data.get('horario_entrada')
            horario_saida = data.get('horario_saida')
            nome_horario = data.get('nome_horario')  # Nome do horário pré-definido
            tipo_horario = data.get('tipo_horario')
            horarios_json_str = data.get('horarios_json')
            login = data.get('login')
            senha = data.get('senha')
            home_office = data.get('home_office', False)
            foto = None
            # Intervalo personalizado (JSON mode)
            intervalo_personalizado = bool(data.get('intervalo_personalizado', False))
            intervalo_emp = data.get('intervalo_emp')
            intervalo_padrao_minutos = data.get('intervalo_padrao_minutos')
            early_entry_overtime = data.get('early_entry_overtime')
            intervalo_automatico_ind = data.get('intervalo_automatico')
            separar_horas_avulsas_ind = data.get('separar_horas_avulsas')

            if not all([nome, cargo]):
                return jsonify({"error": "Nome e cargo são obrigatórios"}), 400
                
        else:
            # Modo FormData (com foto)
            nome = request.form.get('nome')
            cargo = request.form.get('cargo')
            foto = request.files.get('foto')
            cpf = request.form.get('cpf')
            data_admissao = request.form.get('data_admissao')
            horario_entrada = request.form.get('horario_entrada')
            horario_saida = request.form.get('horario_saida')
            nome_horario = request.form.get('nome_horario')  # Nome do horário pré-definido
            tipo_horario = request.form.get('tipo_horario')
            horarios_json_str = request.form.get('horarios_json')
            login = request.form.get('login')
            senha = request.form.get('senha')
            home_office = request.form.get('home_office', 'false').lower() == 'true'

            # Intervalo personalizado (opcional)
            intervalo_personalizado = request.form.get('intervalo_personalizado', 'false').lower() == 'true'
            intervalo_emp = None
            intervalo_emp_val = request.form.get('intervalo_emp')
            if intervalo_emp_val:
                try:
                    intervalo_emp = int(intervalo_emp_val)
                except Exception:
                    intervalo_emp = None
            intervalo_padrao_minutos = request.form.get('intervalo_padrao_minutos')
            early_entry_overtime = request.form.get('early_entry_overtime')
            intervalo_automatico_ind = request.form.get('intervalo_automatico')
            separar_horas_avulsas_ind = request.form.get('separar_horas_avulsas')

            if not all([nome, cargo, foto]):
                return jsonify({"error": "Nome, cargo e foto são obrigatórios"}), 400

        # Hash da senha se fornecida
        senha_hash = None
        if senha:
            from utils.auth import hash_password
            senha_hash = hash_password(senha)
        
        # Dados da empresa a partir do token
        empresa_nome = payload.get('empresa_nome')
        empresa_id = payload.get('company_id')

        # Login/ID único e fácil: nome.sobrenome (normalizado, sem acento, minúsculo).
        # Colisão dentro da empresa -> sufixo numérico incremental (joao.silva, joao.silva2, ...).
        # get_item é ponto único (não scan) — mantém a regra do projeto de nunca escanear a tabela.
        partes_nome = [p for p in nome.strip().split(' ') if p]
        primeiro_nome_normalizado = normalizar_string(partes_nome[0].lower()) if partes_nome else 'user'
        if len(partes_nome) > 1:
            ultimo_nome_normalizado = normalizar_string(partes_nome[-1].lower())
            login_base = f"{primeiro_nome_normalizado}.{ultimo_nome_normalizado}"
        else:
            login_base = primeiro_nome_normalizado

        funcionario_id = login_base
        sufixo = 1
        while True:
            existente = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': funcionario_id}).get('Item')
            if not existente:
                break
            sufixo += 1
            funcionario_id = f"{login_base}{sufixo}"
        print(f"[CADASTRO] Nome original: {nome}, Login gerado: {funcionario_id}")
        
        foto_s3_key = None
        face_id = None
        temp_path = None

        # Processar foto se fornecida
        if foto:
            foto_nome = f"funcionarios/{funcionario_id}.jpg"
            temp_path = os.path.join(tempfile.gettempdir(), foto_nome.split('/')[-1])
            foto.save(temp_path)
            foto_s3_key = enviar_s3(temp_path, foto_nome, empresa_id)

            # Indexar no Rekognition
            with open(temp_path, 'rb') as image:
                _raw_bytes = image.read()
            if rekognition:
                    rekognition_response = rekognition.index_faces(
                        CollectionId=COLLECTION,
                        Image={'Bytes': _resize_for_rekognition(_raw_bytes)},
                        ExternalImageId=f"{empresa_id}_{funcionario_id}",
                        MaxFaces=1,
                        QualityFilter="AUTO",
                        DetectionAttributes=["DEFAULT"]
                    )
            else:
                    rekognition_response = {'FaceRecords': []}

            if not rekognition_response['FaceRecords']:
                if temp_path:
                    os.remove(temp_path)
                return jsonify({"error": "Nenhum rosto detectado na imagem."}), 400

            face_id = rekognition_response['FaceRecords'][0]['Face']['FaceId']

        # Preparar item do funcionário
        # Usar timezone do Brasil (UTC-3)
        try:
            br_tz = ZoneInfo('America/Sao_Paulo')
            data_hoje = datetime.now(br_tz).strftime('%Y-%m-%d')
        except:
            # Fallback se zoneinfo não estiver disponível
            data_hoje = datetime.now().strftime('%Y-%m-%d')
        
        print(f'[CADASTRO] Data de cadastro sendo salva: {data_hoje}')
        
        funcionario_item = {
            'company_id': empresa_id,  # Partition key
            'id': funcionario_id,      # Sort key
            'nome': nome,
            'cargo': cargo,
            'empresa_nome': empresa_nome,
            'data_cadastro': data_hoje
        }
        
        # Adicionar campos opcionais
        if foto_s3_key:
            funcionario_item['foto_s3_key'] = foto_s3_key
        if face_id:
            funcionario_item['face_id'] = face_id
        if cpf:
            funcionario_item['cpf'] = cpf
        if data_admissao:
            funcionario_item['data_admissao'] = str(data_admissao).strip()[:10]
        if horario_entrada:
            funcionario_item['horario_entrada'] = horario_entrada
        if horario_saida:
            funcionario_item['horario_saida'] = horario_saida
        if nome_horario:
            funcionario_item['pred_hora'] = nome_horario
            print(f'[CADASTRO] pred_hora salva: {nome_horario}')
        # login sempre igual ao id gerado acima — é o que o funcionário usa pra entrar no
        # app (login_funcionario autentica pelo id). Ignora qualquer 'login' enviado pelo
        # cliente; o backend é a autoridade sobre esse valor.
        funcionario_item['login'] = funcionario_id
        if senha_hash:
            funcionario_item['senha_hash'] = senha_hash
        
        # Campo home_office (para não exigir geolocalização)
        funcionario_item['home_office'] = home_office
        
        # Campos de exclusão lógica (iniciar como ativo)
        funcionario_item['is_active'] = True
        funcionario_item['ativo'] = True
        funcionario_item['deleted_at'] = None
        # Definir intervalo efetivo do funcionário
        if request.content_type and 'application/json' in (request.content_type or ''):
            # JSON mode: use parsed values
            if intervalo_personalizado:
                funcionario_item['intervalo_personalizado'] = True
                try:
                    funcionario_item['intervalo_emp'] = int(intervalo_emp) if intervalo_emp is not None else None
                except Exception:
                    funcionario_item['intervalo_emp'] = None
            else:
                funcionario_item['intervalo_personalizado'] = False
                try:
                    cfg_resp = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
                    cfg = cfg_resp.get('Item', {})
                    if cfg.get('intervalo_automatico', False):
                        funcionario_item['intervalo_emp'] = int(cfg.get('duracao_intervalo', 60))
                    else:
                        funcionario_item['intervalo_emp'] = None
                except Exception:
                    funcionario_item['intervalo_emp'] = None
        else:
            # FormData mode: use extracted form values
            if intervalo_personalizado:
                funcionario_item['intervalo_personalizado'] = True
                funcionario_item['intervalo_emp'] = intervalo_emp if intervalo_emp is not None else None
            else:
                funcionario_item['intervalo_personalizado'] = False
                # Puxar duração padrão da config da empresa (apenas se intervalo automático estiver ativo)
                try:
                    cfg_resp = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
                    cfg = cfg_resp.get('Item', {})
                    if cfg.get('intervalo_automatico', False):
                        funcionario_item['intervalo_emp'] = int(cfg.get('duracao_intervalo', 60))
                    else:
                        funcionario_item['intervalo_emp'] = None
                except Exception:
                    funcionario_item['intervalo_emp'] = None

        # Novo campo: intervalo_padrao_minutos (0 é válido = sem intervalo)
        # Ausente/vazio/'empresa' = usar configuração da empresa (sem override).
        if intervalo_padrao_minutos is not None and str(intervalo_padrao_minutos).strip() not in ('', 'empresa'):
            try:
                funcionario_item['intervalo_padrao_minutos'] = int(intervalo_padrao_minutos)
            except Exception:
                pass

        # Configuração individual de jornada: entrada antecipada como hora extra.
        # Ausente/vazio/'empresa' = usar configuração da empresa (sem override).
        if early_entry_overtime is not None:
            if isinstance(early_entry_overtime, bool):
                funcionario_item['early_entry_overtime'] = early_entry_overtime
            elif str(early_entry_overtime).strip().lower() not in ('', 'empresa'):
                funcionario_item['early_entry_overtime'] = str(early_entry_overtime).strip().lower() == 'true'

        # Modo do intervalo: manual/automático. Ausente/vazio/'empresa' = usar empresa.
        if intervalo_automatico_ind is not None:
            if isinstance(intervalo_automatico_ind, bool):
                funcionario_item['intervalo_automatico'] = intervalo_automatico_ind
            elif str(intervalo_automatico_ind).strip().lower() not in ('', 'empresa'):
                funcionario_item['intervalo_automatico'] = str(intervalo_automatico_ind).strip().lower() == 'true'

        if separar_horas_avulsas_ind is not None:
            funcionario_item['separar_horas_avulsas'] = (
                separar_horas_avulsas_ind if isinstance(separar_horas_avulsas_ind, bool)
                else str(separar_horas_avulsas_ind).strip().lower() == 'true'
            )

        # Aplicar regras de horário por dia
        if tipo_horario == 'variavel':
            funcionario_item.pop('horario_entrada', None)
            funcionario_item.pop('horario_saida', None)
            funcionario_item.pop('pred_hora', None)
            funcionario_item.pop('custom_schedule', None)
        else:
            presets = _get_company_presets(empresa_id)
            # Usar apenas nome_horario explícito (nunca cargo como fallback)
            preset = _find_preset_by_name(presets, nome_horario) if nome_horario else None
            if preset:
                _apply_preset_to_employee(funcionario_item, preset)
            elif horarios_json_str:
                try:
                    import json as _json
                    horarios_dict = _json.loads(horarios_json_str)
                    weekly = pt_schedule_to_weekly(horarios_dict)
                    if weekly:
                        funcionario_item['custom_schedule'] = weekly
                    entrada_calc, saida_calc = get_first_active_times(horarios_dict)
                    if entrada_calc:
                        funcionario_item['horario_entrada'] = entrada_calc
                    if saida_calc:
                        funcionario_item['horario_saida'] = saida_calc
                    if nome_horario:
                        funcionario_item['pred_hora'] = nome_horario
                except Exception as e:
                    print(f"[CADASTRO] Erro ao processar horarios_json: {e}")
            elif horario_entrada and horario_saida:
                funcionario_item['custom_schedule'] = build_weekly_from_legacy(horario_entrada, horario_saida)

        # Salvar no DynamoDB (Employees table uses company_id as partition key)
        tabela_funcionarios.put_item(Item=funcionario_item)
        
        # Salvar horário pré-definido se fornecido
        if nome_horario and horario_entrada and horario_saida:
            try:
                response = tabela_configuracoes.get_item(
                    Key={'company_id': empresa_id}
                )

                config_item = response.get('Item', {})
                horarios = config_item.get('horarios_preset', [])

                if not isinstance(horarios, list):
                    horarios = []

                horario_existente = next((h for h in horarios if h['nome'] == nome_horario), None)

                if not horario_existente:
                    horario_id = str(uuid.uuid4())
                    horarios.append({
                        'id': horario_id,
                        'nome': nome_horario,
                        'horarios': build_pt_schedule_from_legacy(horario_entrada, horario_saida),
                        'horario_entrada': horario_entrada,
                        'horario_saida': horario_saida,
                        'data_criacao': datetime.now().isoformat()
                    })

                    tabela_configuracoes.update_item(
                        Key={'company_id': empresa_id},
                        UpdateExpression='SET horarios_preset = :hp, updated_at = :ua',
                        ExpressionAttributeValues={
                            ':hp': horarios,
                            ':ua': datetime.now().isoformat()
                        }
                    )
                    print(f"[CADASTRO] Horário pré-definido '{nome_horario}' criado com sucesso")
            except Exception as e:
                print(f"[AVISO] Erro ao salvar horário pré-definido: {e}")
        
        # Limpar arquivo temporário se foi criado
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

        return jsonify({
            "success": True,
            "id": funcionario_id,
            "nome": nome,
            "cargo": cargo,
            "foto_url": generate_presigned_url(foto_s3_key, expiration_seconds=300) if foto_s3_key else None,
            "horario_entrada": horario_entrada,
            "horario_saida": horario_saida,
            "data_cadastro": data_hoje,
            "status": True  # Ativado por padrão
        }), 201

    except Exception as e:
        print(f"Erro ao cadastrar funcionário: {str(e)}")
        return jsonify({"error": str(e)}), 500

@routes.route('/registros', methods=['GET'])
@token_required
def listar_registros(payload):
    data_inicio = request.args.get('inicio')
    data_fim = request.args.get('fim')
    nome_funcionario = request.args.get('nome')
    funcionario_id = request.args.get('funcionario_id')
    
    try:
        # Verificar se é um token de funcionário tentando acessar
        tipo = payload.get('tipo')
        if tipo == 'funcionario':
            return jsonify({'error': 'Acesso negado. Use o endpoint /api/funcionario/registros'}), 403
        
        empresa_id = payload.get('company_id')
        print(f"[DEBUG] empresa_id: {empresa_id}")
        
        if not empresa_id:
            return jsonify({'error': 'Empresa ID não encontrado no token'}), 400
        
        # Buscar configurações da empresa para cálculo de status
        try:
            config_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
            configuracoes = config_response.get('Item', {})
            print(f"[DEBUG REGISTROS] Configurações da empresa: {configuracoes}")
        except Exception as e:
            print(f"[DEBUG REGISTROS] Erro ao buscar configurações: {e}")
            configuracoes = {}
        
        def _parse_bool_config(val, default=False):
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                return val.strip().lower() in ('true', '1', 'yes')
            try:
                return bool(int(val))
            except Exception:
                return default

        # Valores padrão para cálculos
        tolerancia_atraso = int(configuracoes.get('tolerancia_atraso', 5))
        intervalo_automatico = _parse_bool_config(configuracoes.get('intervalo_automatico', False))
        duracao_intervalo = int(configuracoes.get('duracao_intervalo', 60))

        funcionarios_map = {}  # Cache de funcionários para evitar múltiplas queries
        funcionarios_filtrados = []
        
        # Buscar apenas funcionários da empresa — query por hash key (company_id)
        try:
            _emp_kw: dict = {'KeyConditionExpression': Key('company_id').eq(empresa_id)}
            if nome_funcionario:
                _emp_kw['FilterExpression'] = Attr('nome').contains(nome_funcionario)
            funcionarios_items = []
            while True:
                _emp_resp = tabela_funcionarios.query(**_emp_kw)
                funcionarios_items.extend(_emp_resp.get('Items', []))
                _emp_last = _emp_resp.get('LastEvaluatedKey')
                if not _emp_last:
                    break
                _emp_kw['ExclusiveStartKey'] = _emp_last
            funcionarios_filtrados = [f['id'] for f in funcionarios_items]
            # Criar mapa de funcionários para acesso rápido
            funcionarios_map = {f['id']: f for f in funcionarios_items}
            print(f"[DEBUG] funcionarios_filtrados: {funcionarios_filtrados}")
            
        except Exception as e:
            print(f"[DEBUG] Erro ao buscar funcionários: {str(e)}")
            return jsonify({'error': 'Erro ao buscar funcionários da empresa'}), 500
        
        if funcionario_id:
            # Só permite se o funcionário for da empresa
            if funcionario_id in funcionarios_filtrados:
                funcionarios_filtrados = [funcionario_id]
            else:
                funcionarios_filtrados = []
        
        # Se não houver funcionários na empresa, retornar vazio
        if not funcionarios_filtrados:
            print("[DEBUG] Nenhum funcionário encontrado na empresa")
            return jsonify([])
        
        # Construir filtro de registros para o novo schema TimeRecords
        try:
            # Query por company_id (hash key) — evita ler registros de outras empresas.
            # Filtragem por data e employee feita em Python via normalizer (igual antes).
            print(f"[DEBUG] Executando query paginada na tabela TimeRecords...")
            registros = []
            _qry_kw: dict = {'KeyConditionExpression': Key('company_id').eq(empresa_id)}
            while True:
                _resp = tabela_registros.query(**_qry_kw)
                registros.extend(_resp.get('Items', []))
                _last = _resp.get('LastEvaluatedKey')
                if not _last:
                    break
                _qry_kw['ExclusiveStartKey'] = _last
            print(f"[DEBUG] Encontrados {len(registros)} registros (query paginada)")

            # Filtrar via normalizer canônico (mesma lógica do /api/registros-diarios)
            # case-insensitive, suporta data_hora_calculo, data_hora, composite key
            registros = _norm_filtrar(
                registros,
                start_date=data_inicio or None,
                end_date=data_fim or None,
                employee_id=funcionario_id or None,
                ignorar_invalidos=False,  # status já filtrado abaixo na formatação
            )
            print(f"[DEBUG] Após filtro canônico: {len(registros)} registros (func={funcionario_id})")

            # Debug: mostrar estrutura dos registros
            if registros:
                print(f"[DEBUG] Exemplo de registro (novo schema): {registros[0]}")

            # Agrupar via normalizer canônico
            registros_por_func_data = _norm_agrupar(registros)
            
            # Converter schema novo para formato esperado pelo frontend
            registros_formatados = []
            
            # Primeiro passo: calcular status para cada par entrada/saída do mesmo dia
            status_por_func_data = {}  # Armazena os status calculados por funcionário/data
            
            for chave, regs_do_dia in registros_por_func_data.items():
                employee_id = chave.split('#')[0]
                date_str = chave.split('#')[1] if '#' in chave else None
                funcionario = funcionarios_map.get(employee_id)
                
                if not funcionario:
                    continue
                    
                try:
                    target_date = datetime.strptime(date_str, '%Y-%m-%d').date() if date_str else None
                except Exception:
                    target_date = None

                if target_date:
                    horario_entrada_esperado, horario_saida_esperado = get_schedule_for_date(funcionario, target_date, configuracoes)
                else:
                    horario_entrada_esperado = funcionario.get('horario_entrada')
                    horario_saida_esperado = funcionario.get('horario_saida')

                if not horario_entrada_esperado or not horario_saida_esperado:
                    continue

                # Encontrar entrada e saída do dia — apenas registros ATIVO
                entrada_reg = None
                saida_reg = None

                for r in regs_do_dia:
                    if str(r.get('status', 'ATIVO')).upper() in ('INVALIDADO', 'AJUSTADO'):
                        continue
                    r_tipo = r.get('type', r.get('tipo', ''))
                    if r_tipo == 'entrada' and not entrada_reg:
                        entrada_reg = r
                    elif r_tipo in ('saída', 'saida'):
                        saida_reg = r
                
                # Calcular status se temos entrada e saída
                if entrada_reg and saida_reg:
                    try:
                        # Extrair horários reais
                        entrada_key = entrada_reg.get('employee_id#date_time', '')
                        saida_key = saida_reg.get('employee_id#date_time', '')
                        
                        if '#' in entrada_key:
                            _, entrada_data_hora = entrada_key.split('#', 1)
                            # Suporta 'YYYY-MM-DD HH:MM:SS' e 'YYYY-MM-DDTHH:MM:SS'
                            horario_entrada_real = entrada_data_hora[11:16] if len(entrada_data_hora) > 10 else '00:00'
                        else:
                            horario_entrada_real = '00:00'

                        if '#' in saida_key:
                            _, saida_data_hora = saida_key.split('#', 1)
                            horario_saida_real = saida_data_hora[11:16] if len(saida_data_hora) > 10 else '00:00'
                        else:
                            horario_saida_real = '00:00'
                        
                        # Calcular break real se necessário (gap entre 1ª saída e 2ª entrada)
                        dash_break_real = None
                        if not intervalo_automatico:
                            dash_entradas = []
                            dash_saidas = []
                            for r in regs_do_dia:
                                rt = str(r.get('type', r.get('tipo', ''))).lower()
                                rh = r.get('data_hora', '')
                                if rt in ('entrada', 'entry', 'in', 'check-in', 'checkin', 'e'):
                                    dash_entradas.append(rh)
                                elif rt in ('saida', 'saída', 'exit', 'out', 'check-out', 'checkout', 's'):
                                    dash_saidas.append(rh)
                            # Se há 2+ entradas e 1+ saída, o gap é o intervalo
                            if len(dash_saidas) >= 1 and len(dash_entradas) >= 2:
                                try:
                                    bsd = datetime.strptime(dash_saidas[0], '%Y-%m-%d %H:%M:%S')
                                    bed = datetime.strptime(dash_entradas[1], '%Y-%m-%d %H:%M:%S')
                                    dash_break_real = int((bed - bsd).total_seconds() / 60)
                                    if dash_break_real < 0:
                                        dash_break_real = None
                                except:
                                    pass
                        
                        # 3 cases: auto, manual+tem intervalo, manual+sem intervalo
                        dash_func_ti, dash_func_val = _emp_tem_intervalo(funcionario)
                        dash_conta_entrada_antecipada = resolve_early_entry_overtime(funcionario, configuracoes)
                        # Modo de intervalo explícito do funcionário tem prioridade absoluta
                        dash_emp_auto_override = funcionario.get('intervalo_automatico') if isinstance(funcionario, dict) else None
                        dash_intervalo_automatico = (
                            bool(dash_emp_auto_override) if dash_emp_auto_override is not None
                            else (intervalo_automatico or dash_func_ti)
                        )

                        if dash_intervalo_automatico:
                            calculo = calculate_overtime(
                                horario_entrada_esperado,
                                horario_saida_esperado,
                                horario_entrada_real,
                                horario_saida_real,
                                configuracoes,
                                True,
                                dash_func_val if dash_func_ti else duracao_intervalo,
                                None,
                                dash_conta_entrada_antecipada
                            )
                        else:
                            calculo = calculate_overtime(
                                horario_entrada_esperado,
                                horario_saida_esperado,
                                horario_entrada_real,
                                horario_saida_real,
                                configuracoes,
                                False,
                                duracao_intervalo,
                                dash_break_real,
                                dash_conta_entrada_antecipada
                            )
                        
                        # Armazenar status calculado (apenas horas extras e minutos trabalhados)
                        status_por_func_data[chave] = {
                            'horas_extras_minutos': calculo.get('horas_extras_minutos', 0),
                            'horas_trabalhadas_minutos': calculo.get('horas_trabalhadas_minutos', 0)
                        }
                        
                        print(f"[DEBUG CALC] {employee_id}: entrada={horario_entrada_real}, saída={horario_saida_real}, extras={calculo.get('horas_extras_minutos', 0)}")
                    except Exception as calc_err:
                        print(f"[DEBUG] Erro ao calcular status para {employee_id}: {calc_err}")
            
            # Segundo passo: criar registros formatados com status correto
            _fids_low = [f.lower() for f in funcionarios_filtrados] if funcionarios_filtrados else []
            for reg in registros:
                employee_id = _norm_emp(reg)
                data_hora   = _norm_dh(reg)
                data_hora   = str(data_hora) if data_hora else ''

                if funcionario_id and employee_id.lower() != funcionario_id.lower():
                    continue
                if not funcionario_id and _fids_low and employee_id.lower() not in _fids_low:
                    continue

                # Criar registro formatado para o frontend
                tipo_registro = reg.get('type', reg.get('tipo', ''))
                metodo_registro = reg.get('method', reg.get('metodo', 'MANUAL'))

                # Buscar status calculado para este funcionário/data
                data_apenas = _norm_date(data_hora)
                chave = f"{employee_id}#{data_apenas}" if data_apenas else ''
                status_calculado = status_por_func_data.get(chave, {})
                
                # Atribuir status ao registro correto:
                # - ENTRADA: atraso e entrada_antecipada
                # - SAÍDA: horas_extras e saida_antecipada
                horas_extras_minutos = 0
                horas_trabalhadas_minutos = 0
                if tipo_registro in ('saída', 'saida'):
                    horas_extras_minutos = status_calculado.get('horas_extras_minutos', 0)
                composite_key = str(reg.get('employee_id#date_time') or '')
                _status = reg.get('status', 'ATIVO')
                # Normaliza campos de auditoria: invalidar_registro usa invalidado_*, ajustar_registro usa ajustado_*
                _invalidado_por = reg.get('invalidado_por', '') or reg.get('ajustado_por', '')
                _invalidado_em  = reg.get('invalidado_em', '')  or reg.get('ajustado_em', '')
                _justificativa  = reg.get('justificativa', '') or reg.get('justificativa_ajuste', '') or reg.get('motivo', '')
                registro_formatado = {
                    'registro_id': f"{reg.get('company_id', '')}_{composite_key or f'{employee_id}#{data_hora}'}",
                    'funcionario_id': employee_id,
                    'data_hora': data_hora,
                    'type': tipo_registro,
                    'tipo': tipo_registro,
                    'method': metodo_registro,
                    'horas_extras_minutos': horas_extras_minutos,
                    'status': _status,
                    'justificativa': _justificativa,
                    'registro_original_id': reg.get('registro_original_id', ''),
                    'registro_original_key': reg.get('registro_original_key', ''),
                    'ajuste_id': reg.get('ajuste_id', ''),
                    'invalidado_em': _invalidado_em,
                    'invalidado_por': _invalidado_por,
                    'ajustado_por': reg.get('ajustado_por', ''),
                    'ajustado_em': reg.get('ajustado_em', ''),
                    'criado_por': reg.get('criado_por', ''),
                    'criado_em': reg.get('criado_em', ''),
                }
                
                registros_formatados.append(registro_formatado)
            
            registros = registros_formatados
            print(f"[DEBUG] {len(registros)} registros após formatação e filtros")
            
            # Nome do funcionário já vem no registro do novo schema
            # Mas garantir que está presente em todos
            for reg in registros:
                if not reg.get('funcionario_nome'):
                    func_id = reg.get('funcionario_id')
                    if func_id and func_id in funcionarios_map:
                        reg['funcionario_nome'] = funcionarios_map[func_id].get('nome', 'N/A')
                    elif func_id:
                        try:
                            func_resp = tabela_funcionarios.get_item(
                                Key={'company_id': empresa_id, 'id': func_id}
                            )
                            funcionario = func_resp.get('Item')
                            if funcionario:
                                reg['funcionario_nome'] = funcionario.get('nome', 'N/A')
                            else:
                                reg['funcionario_nome'] = 'N/A'
                        except Exception as e:
                            print(f"[DEBUG] Erro ao buscar nome do funcionário {func_id}: {e}")
                            reg['funcionario_nome'] = 'N/A'
            
        except Exception as e:
            print(f"[DEBUG] Erro no scan de registros: {str(e)}")
            return jsonify({'error': f'Erro ao buscar registros: {str(e)}'}), 500
        
        # Normalizar data_hora para 'DD-MM-YYYY HH:MM:SS'
        for reg in registros:
            try:
                dh = reg.get('data_hora') or ''
                dh = str(dh) if dh else ''
                if not dh or len(dh) < 10:
                    continue
                sep = 'T' if 'T' in dh else ' '
                parts = dh.split(sep, 1)
                date_part = parts[0]
                time_part = parts[1][:8] if len(parts) > 1 else '00:00:00'
                date_segs = date_part.split('-')
                if len(date_segs) == 3 and len(date_segs[0]) == 4:  # YYYY-MM-DD
                    yyyy, mm, dd = date_segs
                    reg['data_hora'] = f"{dd}-{mm}-{yyyy} {time_part}"
                elif len(date_segs) == 3 and len(date_segs[2]) == 4:  # DD-MM-YYYY already
                    pass  # already formatted
            except Exception as e:
                print(f"[DEBUG] Erro ao formatar data_hora: {e}")
        
        # SEMPRE retornar registros individuais completos
        print(f"[DEBUG] Retornando {len(registros)} registros individuais")
        return jsonify(registros)
            
    except Exception as e:
        print(f"Erro geral ao filtrar registros: {str(e)}")
        return jsonify({'error': 'Erro interno no servidor', 'message': str(e)}), 500

@routes.route('/registros/resumo', methods=['GET'])
@token_required
def listar_registros_resumo(payload):
    """
    Endpoint para retornar resumo agregado de horas trabalhadas, extras e atrasos por funcionário
    """
    data_inicio = request.args.get('inicio')
    data_fim = request.args.get('fim')
    nome_funcionario = request.args.get('nome')
    funcionario_id = request.args.get('funcionario_id')
    
    try:
        # Verificar se é um token de funcionário tentando acessar
        tipo = payload.get('tipo')
        if tipo == 'funcionario':
            return jsonify({'error': 'Acesso negado. Funcionários não podem acessar resumo de outros'}), 403
        
        empresa_id = payload.get('company_id')
        print(f"[DEBUG RESUMO] empresa_id: {empresa_id}")
        
        if not empresa_id:
            return jsonify({'error': 'Empresa ID não encontrado no token'}), 400
        
        # Buscar configurações da empresa
        try:
            config_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
            configuracoes = config_response.get('Item', {})
            print(f"[DEBUG RESUMO] Configurações: {configuracoes}")
        except Exception as e:
            print(f"[DEBUG RESUMO] Erro ao buscar configurações: {e}")
            configuracoes = {}
        
        # Valores padrão
        tolerancia_atraso = int(configuracoes.get('tolerancia_atraso', 5))
        hora_extra_entrada_antecipada = configuracoes.get('hora_extra_entrada_antecipada', False)
        # Tratamento robusto para o campo de arredondamento: pode ser 'exato' ou valores numéricos em string
        arredondamento_raw = configuracoes.get('arredondamento_horas_extras', 5)
        try:
            # 'exato' será tratado como 0 (sem arredondamento)
            if isinstance(arredondamento_raw, str) and arredondamento_raw.lower() == 'exato':
                arredondamento_horas_extras = 0
            else:
                arredondamento_horas_extras = int(arredondamento_raw)
        except Exception:
            print(f"[DEBUG RESUMO] Valor de arredondamento inválido: {arredondamento_raw}, usando padrão 5")
            arredondamento_horas_extras = 5
        def _parse_bool_config(val, default=False):
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                return val.strip().lower() in ('true', '1', 'yes')
            try:
                return bool(int(val))
            except Exception:
                return default

        intervalo_automatico = _parse_bool_config(configuracoes.get('intervalo_automatico', False))
        duracao_intervalo = int(configuracoes.get('duracao_intervalo', 60))

        funcionarios_filtrados = []
        
        # Buscar funcionários da empresa — query por hash key (company_id)
        try:
            _fkw: dict = {'KeyConditionExpression': Key('company_id').eq(empresa_id)}
            if nome_funcionario:
                _fkw['FilterExpression'] = Attr('nome').contains(nome_funcionario)
            funcionarios_filtrados = []
            while True:
                _fr = tabela_funcionarios.query(**_fkw)
                funcionarios_filtrados.extend(_fr.get('Items', []))
                _fl = _fr.get('LastEvaluatedKey')
                if not _fl:
                    break
                _fkw['ExclusiveStartKey'] = _fl
            print(f"[DEBUG RESUMO] Funcionários encontrados: {len(funcionarios_filtrados)}")
        except Exception as e:
            print(f"[DEBUG RESUMO] Erro ao buscar funcionários: {str(e)}")
            return jsonify({'error': 'Erro ao buscar funcionários da empresa'}), 500
        
        # Filtrar por funcionario_id se fornecido (case-insensitive)
        if funcionario_id:
            funcionarios_filtrados = [f for f in funcionarios_filtrados if f.get('id', '').lower() == funcionario_id.lower()]

        if not funcionarios_filtrados:
            print("[DEBUG RESUMO] Nenhum funcionário encontrado")
            return jsonify([])

        # Buscar TODOS os registros da empresa (sem filtro de data no DynamoDB —
        # Attr('data_hora').between() falha para formatos ISO 8601, data_hora_calculo
        # e registros sem data_hora. Filtro de data é feito em Python via normalizer.)
        try:
            print(f"[DEBUG RESUMO] Iniciando busca de registros - Período: {data_inicio} até {data_fim}")
            # Lookup case-insensitive: lowercase → funcionário original
            func_ids_lower = {f['id'].lower(): f for f in funcionarios_filtrados}
            print(f"[DEBUG RESUMO] Buscando para {len(func_ids_lower)} funcionários")

            registros_raw = []
            _rq_kw: dict = {'KeyConditionExpression': Key('company_id').eq(empresa_id)}
            while True:
                response = tabela_registros.query(**_rq_kw)
                registros_raw.extend(response.get('Items', []))
                last_key = response.get('LastEvaluatedKey')
                if not last_key:
                    break
                _rq_kw['ExclusiveStartKey'] = last_key

            print(f"[DEBUG RESUMO] Registros raw encontrados (scan completo): {len(registros_raw)}")

            # Filtrar via normalizer canônico (mesma lógica do /api/registros-diarios)
            registros_raw = _norm_filtrar(
                registros_raw,
                start_date=data_inicio or None,
                end_date=data_fim or None,
                employee_id=None,  # filtro de employee feito abaixo com lookup
                ignorar_invalidos=True,
            )
            print(f"[DEBUG RESUMO] Após filtro canonico de data: {len(registros_raw)}")

            # Filtrar por employee_id usando normalizer canônico (case-insensitive)
            registros = []
            _descartados_motivo: dict = {}
            for item in registros_raw:
                # Usar extração canônica (prioriza funcionario_id > employee_id > composite)
                employee_id = _norm_emp(item)

                if not employee_id:
                    _descartados_motivo['sem_employee_id'] = _descartados_motivo.get('sem_employee_id', 0) + 1
                    continue

                emp_low = employee_id.lower()
                func_obj = func_ids_lower.get(emp_low)
                if func_obj is None:
                    _descartados_motivo['nao_pertence_empresa'] = _descartados_motivo.get('nao_pertence_empresa', 0) + 1
                    continue
                
                # Usar extração canônica para data_hora
                dh_raw = _norm_dh(item)
                data_hora_calculo = item.get('data_hora_calculo') or dh_raw
                tipo = item.get('type') or item.get('tipo')

                # Normalizar data para DD-MM-YYYY HH:MM:SS
                def _fmt_dh(dh):
                    if not dh:
                        return dh
                    sep = 'T' if 'T' in dh else ' '
                    parts = dh.split(sep, 1)
                    date_part = parts[0]
                    time_part = parts[1][:8] if len(parts) > 1 else '00:00:00'
                    segs = date_part.split('-')
                    if len(segs) == 3 and len(segs[0]) == 4:
                        return f"{segs[2]}-{segs[1]}-{segs[0]} {time_part}"
                    return f"{date_part} {time_part}"

                data_hora_formatada = _fmt_dh(dh_raw)
                data_hora_calculo_fmt = _fmt_dh(data_hora_calculo) if data_hora_calculo != dh_raw else data_hora_formatada

                registro_formatado = {
                    'employee_id': func_obj.get('id', employee_id),  # canonical ID
                    'data_hora': data_hora_formatada,
                    'data_hora_calculo': data_hora_calculo_fmt,
                    'tipo': tipo,
                }
                registros.append(registro_formatado)

            print(f"[DEBUG RESUMO] Registros filtrados e formatados: {len(registros)}")
            if _descartados_motivo:
                print(f"[DEBUG RESUMO] Descartados: {_descartados_motivo}")
        except Exception as e:
            print(f"[DEBUG RESUMO] Erro ao buscar registros: {str(e)}")
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Erro ao buscar registros: {str(e)}'}), 500
        
        # Agrupar registros por funcionário e data
        registros_por_funcionario_data = {}
        for reg in registros:
            func_id = reg.get('employee_id')
            data_hora_completa = reg.get('data_hora', '')
            if not func_id or not data_hora_completa:
                continue
            data = data_hora_completa.split(' ')[0]  # DD-MM-YYYY
            if func_id not in registros_por_funcionario_data:
                registros_por_funcionario_data[func_id] = {}
            if data not in registros_por_funcionario_data[func_id]:
                registros_por_funcionario_data[func_id][data] = []
            registros_por_funcionario_data[func_id][data].append(reg)
        
        # Calcular resumo para cada funcionário (OTIMIZADO)
        resultado_resumo = []
        
        print(f"[DEBUG RESUMO] Calculando resumo para {len(funcionarios_filtrados)} funcionários")
        
        # Limitar processamento para evitar timeout
        max_funcionarios = 50  # Aumentado para 50 funcionários  
        funcionarios_processados = 0
        
        for funcionario in funcionarios_filtrados:
            # Parar se atingir limite
            if funcionarios_processados >= max_funcionarios:
                print(f"[DEBUG RESUMO] Limite de {max_funcionarios} funcionários atingido")
                break
                
            func_id = funcionario['id']
            func_nome = funcionario.get('nome', 'Desconhecido')
            
            print(f"[DEBUG RESUMO] Processando funcionário: {func_nome} ({func_id})")
            
            total_horas_trabalhadas_min = 0
            total_horas_extras_min = 0
            total_atrasos_min = 0
            
            # Se o funcionário tem registros
            if func_id in registros_por_funcionario_data:
                for data, regs_do_dia in registros_por_funcionario_data[func_id].items():
                    # Ordenar registros por hora
                    regs_do_dia.sort(key=lambda x: x.get('data_hora', ''))
                    
                    # Encontrar primeira entrada, última saída, e gap entre pares (intervalo)
                    entrada = None
                    saida = None
                    all_entradas = []
                    all_saidas = []

                    def _normalize_type(t):
                        if not t:
                            return ''
                        s = str(t).strip().lower()
                        s = s.replace('á', 'a').replace('ã', 'a').replace('â', 'a')
                        s = s.replace('í', 'i').replace('ó', 'o').replace('ú', 'u')
                        s = s.replace('é', 'e').replace('ê', 'e').replace('ô', 'o')
                        return s

                    for reg in regs_do_dia:
                        reg_tipo = _normalize_type(reg.get('tipo') or reg.get('type') or '')
                        is_entry = reg_tipo in ('entrada', 'in', 'retorno_almoco') or reg_tipo.startswith('entrada') or 'entry' in reg_tipo
                        is_exit = reg_tipo in ('saida', 'out', 'saida_almoco', 'saida_antecipada') or reg_tipo.startswith('saida') or 'out' in reg_tipo

                        hora_para_calculo = reg.get('data_hora_calculo') or reg.get('data_hora', '')

                        if is_entry:
                            all_entradas.append(hora_para_calculo)
                            if not entrada:
                                entrada = hora_para_calculo
                        if is_exit:
                            all_saidas.append(hora_para_calculo)
                            saida = hora_para_calculo
                    
                    # Posição cronológica define o papel de cada batida:
                    # Se a última batida é uma entrada (mais entradas que saídas),
                    # o dia está incompleto: 2ª batida=saída intervalo, 3ª=volta, sem saída final.
                    if not intervalo_automatico and len(all_entradas) > len(all_saidas):
                        # 3-batidas: entrada, saída-intervalo, volta — sem saída final
                        saida = None
                        break_start_hora = all_saidas[0] if all_saidas else None
                        break_end_hora = all_entradas[1] if len(all_entradas) >= 2 else None
                    else:
                        # Dia completo (2 ou 4 batidas)
                        break_start_hora = all_saidas[0] if len(all_saidas) >= 1 and len(all_entradas) >= 2 else None
                        break_end_hora = all_entradas[1] if len(all_entradas) >= 2 and len(all_saidas) >= 1 else None
                    
                    if entrada and saida:
                        try:
                            try:
                                target_date = datetime.strptime(data, '%d-%m-%Y').date()
                            except Exception:
                                try:
                                    target_date = datetime.strptime(data, '%Y-%m-%d').date()
                                except Exception:
                                    target_date = None

                            if target_date:
                                horario_entrada_esperado, horario_saida_esperado = get_schedule_for_date(funcionario, target_date, configuracoes)
                            else:
                                horario_entrada_esperado = funcionario.get('horario_entrada')
                                horario_saida_esperado = funcionario.get('horario_saida')

                            def _try_parse_dt(value):
                                for fmt in ('%d-%m-%Y %H:%M:%S', '%d-%m-%Y %H:%M', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
                                    try:
                                        return datetime.strptime(value, fmt)
                                    except Exception:
                                        continue
                                try:
                                    return datetime.fromisoformat(value)
                                except Exception:
                                    raise ValueError(f"Formato de data inesperado: {value}")

                            entrada_dt = _try_parse_dt(entrada)
                            saida_dt = _try_parse_dt(saida)
                            
                            # ============================================================
                            # CÁLCULO COM TOLERÂNCIA (mesma lógica do routes_daily.py)
                            # ============================================================
                            # - Entrada dentro da tolerância → arredonda para horário padrão
                            # - Entrada além da tolerância → usa horário real
                            # - Saída dentro da tolerância → arredonda para horário padrão
                            # - Saída além da tolerância → horas totais até horário padrão,
                            #   excedente = hora extra
                            # ============================================================
                            
                            horas_extras_min = 0
                            atraso_min = 0
                            
                            if horario_entrada_esperado and horario_saida_esperado:
                                try:
                                    # Parse horários esperados para o mesmo dia
                                    data_parte = entrada_dt.strftime('%Y-%m-%d')
                                    entrada_esperada = datetime.strptime(f"{data_parte} {horario_entrada_esperado}", '%Y-%m-%d %H:%M')
                                    saida_esperada = datetime.strptime(f"{data_parte} {horario_saida_esperado}", '%Y-%m-%d %H:%M')
                                    
                                    # Determinar início efetivo
                                    diff_entrada_min = int((entrada_dt - entrada_esperada).total_seconds() / 60)
                                    if abs(diff_entrada_min) <= tolerancia_atraso:
                                        # Dentro da tolerância: arredondar para horário padrão
                                        inicio_efetivo = entrada_esperada
                                    elif diff_entrada_min > tolerancia_atraso:
                                        # Atrasado além da tolerância: usa horário real
                                        inicio_efetivo = entrada_dt
                                        atraso_min = diff_entrada_min
                                    else:
                                        # Antecipado além da tolerância: usa horário real
                                        inicio_efetivo = entrada_dt
                                    
                                    # Determinar fim efetivo
                                    diff_saida_min = int((saida_dt - saida_esperada).total_seconds() / 60)
                                    if abs(diff_saida_min) <= tolerancia_atraso:
                                        # Dentro da tolerância: arredondar para horário padrão
                                        fim_efetivo = saida_esperada
                                    elif diff_saida_min > tolerancia_atraso:
                                        # Saiu depois da tolerância: total até horário padrão, excedente = extra
                                        fim_efetivo = saida_esperada
                                        horas_extras_min = diff_saida_min
                                    else:
                                        # Saiu antes além da tolerância: usa horário real
                                        fim_efetivo = saida_dt
                                    
                                    # Horas extras por entrada antecipada (se configurado)
                                    if hora_extra_entrada_antecipada and entrada_dt < entrada_esperada:
                                        antecipacao_min = int((entrada_esperada - entrada_dt).total_seconds() / 60)
                                        if antecipacao_min > tolerancia_atraso:
                                            horas_extras_min += antecipacao_min
                                    
                                    # Calcular horas trabalhadas
                                    minutos_trabalhados = int((fim_efetivo - inicio_efetivo).total_seconds() / 60)
                                    
                                    # Descontar intervalo
                                    # intervalo_automatico (empresa) → desconta duração padrão automaticamente
                                    # Funcionário COM intervalo_emp → desconta fixo
                                    # Funcionário SEM intervalo_emp → desconta gap real das batidas
                                    func_tem_intervalo, func_intervalo_val = _emp_tem_intervalo(funcionario)

                                    if intervalo_automatico:
                                        # Almoço automático: desconta duração padrão, ignora registros intermediários
                                        if duracao_intervalo > 0 and minutos_trabalhados > duracao_intervalo:
                                            minutos_trabalhados -= duracao_intervalo
                                    elif func_tem_intervalo and func_intervalo_val > 0:
                                        if minutos_trabalhados > func_intervalo_val:
                                            minutos_trabalhados -= func_intervalo_val
                                    elif not func_tem_intervalo and break_start_hora and break_end_hora:
                                        # Sem intervalo pré-definido: gap entre 1ª saída e 2ª entrada
                                        try:
                                            bs_dt = _try_parse_dt(break_start_hora)
                                            be_dt = _try_parse_dt(break_end_hora)
                                            break_real_min = int((be_dt - bs_dt).total_seconds() / 60)
                                            if break_real_min > 0 and break_real_min < minutos_trabalhados:
                                                minutos_trabalhados -= break_real_min
                                        except Exception as brk_err:
                                            print(f"[DEBUG RESUMO] Erro ao calcular intervalo real: {brk_err}")
                                    
                                    if minutos_trabalhados < 0:
                                        minutos_trabalhados = 0
                                    
                                    print(f"[DEBUG RESUMO] {func_nome} dia {data}: entrada={entrada_dt.strftime('%H:%M')}, saida={saida_dt.strftime('%H:%M')}, "
                                          f"esperado={horario_entrada_esperado}-{horario_saida_esperado}, tol={tolerancia_atraso}, "
                                          f"inicio_efetivo={inicio_efetivo.strftime('%H:%M')}, fim_efetivo={fim_efetivo.strftime('%H:%M')}, "
                                          f"trabalhado={minutos_trabalhados}min, extras={horas_extras_min}min")
                                    
                                    total_horas_trabalhadas_min += minutos_trabalhados
                                    total_horas_extras_min += horas_extras_min
                                    total_atrasos_min += atraso_min
                                    
                                except Exception as e:
                                    print(f"[DEBUG RESUMO] Erro ao processar horários esperados: {e}")
                                    import traceback
                                    traceback.print_exc()
                                    # Fallback: calcular bruto
                                    horas_brutas_min = int((saida_dt - entrada_dt).total_seconds() / 60)
                                    fb_tem_intervalo, fb_intervalo_val = _emp_tem_intervalo(funcionario)
                                    if intervalo_automatico:
                                        if duracao_intervalo > 0:
                                            horas_brutas_min = max(0, horas_brutas_min - duracao_intervalo)
                                    elif fb_tem_intervalo and fb_intervalo_val > 0:
                                        horas_brutas_min = max(0, horas_brutas_min - fb_intervalo_val)
                                    elif not fb_tem_intervalo and break_start_hora and break_end_hora:
                                        try:
                                            bs_dt2 = _try_parse_dt(break_start_hora)
                                            be_dt2 = _try_parse_dt(break_end_hora)
                                            brk_min = int((be_dt2 - bs_dt2).total_seconds() / 60)
                                            if brk_min > 0:
                                                horas_brutas_min = max(0, horas_brutas_min - brk_min)
                                        except Exception:
                                            pass
                                    total_horas_trabalhadas_min += horas_brutas_min
                            else:
                                # Sem horários esperados: calcular bruto
                                horas_brutas_min = int((saida_dt - entrada_dt).total_seconds() / 60)
                                nh_tem_intervalo, nh_intervalo_val = _emp_tem_intervalo(funcionario)
                                if intervalo_automatico:
                                    if duracao_intervalo > 0:
                                        horas_brutas_min = max(0, horas_brutas_min - duracao_intervalo)
                                elif nh_tem_intervalo and nh_intervalo_val > 0:
                                    horas_brutas_min = max(0, horas_brutas_min - nh_intervalo_val)
                                elif not nh_tem_intervalo and break_start_hora and break_end_hora:
                                    try:
                                        bs_dt3 = _try_parse_dt(break_start_hora)
                                        be_dt3 = _try_parse_dt(break_end_hora)
                                        brk_min3 = int((be_dt3 - bs_dt3).total_seconds() / 60)
                                        if brk_min3 > 0:
                                            horas_brutas_min = max(0, horas_brutas_min - brk_min3)
                                    except Exception:
                                        pass
                                total_horas_trabalhadas_min += horas_brutas_min
                        
                        except Exception as e:
                            print(f"[DEBUG RESUMO] Erro ao calcular horas para {func_id} em {data}: {str(e)}")
            
            # Calcular total de registros
            total_registros = sum(len(regs_do_dia) for regs_do_dia in registros_por_funcionario_data.get(func_id, {}).values())
            
            # Formatar para HH:MM
            def min_para_hhmm(minutos):
                horas = minutos // 60
                mins = minutos % 60
                return f"{horas:02d}:{mins:02d}"
            
            resultado_resumo.append({
                'funcionario_id': func_id,
                'funcionario_nome': func_nome,
                'horas_trabalhadas': min_para_hhmm(total_horas_trabalhadas_min),
                'horas_extras': min_para_hhmm(total_horas_extras_min),
                'horas_trabalhadas_minutos': total_horas_trabalhadas_min,
                'horas_extras_minutos': total_horas_extras_min,
                'atraso_minutos': total_atrasos_min,
                'total_registros': total_registros
            })
            
            funcionarios_processados += 1
        
        print(f"[DEBUG RESUMO] Retornando resumo com {len(resultado_resumo)} funcionários")
        return jsonify(resultado_resumo)
    
    except Exception as e:
        print(f"[DEBUG RESUMO] Erro geral: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': 'Erro interno no servidor', 'message': str(e)}), 500

@routes.route('/funcionarios', methods=['GET'])
@token_required
def listar_funcionarios(payload):
    """
    Retorna lista de funcionários da empresa do usuário autenticado
    """
    try:
        empresa_id = payload.get('company_id')
        if not empresa_id:
            return jsonify({'error': 'Empresa ID não encontrado no token'}), 400
        response_func = tabela_funcionarios.query(
            KeyConditionExpression=Key('company_id').eq(empresa_id)
        )
        funcionarios = response_func.get('Items', [])
        # Padronizar para id/nome
        # Retornar todos os campos relevantes de cada funcionário
        funcionarios_list = []
        for f in funcionarios:
            # foto_url nunca é persistido no item (é presigned, expira) — sempre
            # regenerado aqui a partir de foto_s3_key. Sem isso, a foto some da
            # listagem assim que o campo antigo expira ou é sobrescrito num PUT.
            foto_s3_key = f.get('foto_s3_key')
            foto_url = generate_presigned_url(foto_s3_key, expiration_seconds=300) if foto_s3_key else None
            funcionario_dict = {
                'id': f.get('id'),
                'nome': f.get('nome', ''),
                'cargo': f.get('cargo'),
                'cpf': f.get('cpf'),
                'matricula': f.get('matricula'),
                'setor': f.get('setor'),
                'telefone': f.get('telefone'),
                'email': f.get('email'),
                'foto_url': foto_url,
                'data_cadastro': f.get('data_cadastro'),
                'data_admissao': f.get('data_admissao'),
                'horario_entrada': f.get('horario_entrada'),
                'horario_saida': f.get('horario_saida'),
                'ativo': f.get('ativo', f.get('is_active', True)),
                # face_id excluído intencionalmente — dado biométrico interno
                'empresa_nome': f.get('empresa_nome'),
                'empresa_id': f.get('empresa_id', f.get('company_id')),
                'login': f.get('login'),
                'must_change_password': f.get('must_change_password', False),
                'intervalo_personalizado': f.get('intervalo_personalizado', False),
                'intervalo_emp': f.get('intervalo_emp'),
                'intervalo_padrao_minutos': f.get('intervalo_padrao_minutos'),
                'intervalo_automatico': f.get('intervalo_automatico'),
                'early_entry_overtime': f.get('early_entry_overtime'),
                'tolerancia_atraso': f.get('tolerancia_atraso'),
                'custom_schedule': f.get('custom_schedule'),
                'schedule_history': f.get('schedule_history'),
                'pred_hora': f.get('pred_hora'),
                'horario_variavel': f.get('horario_variavel', False),
                'separar_horas_avulsas': f.get('separar_horas_avulsas', False),
            }
            funcionarios_list.append(funcionario_dict)
        return jsonify({'funcionarios': funcionarios_list})
    except Exception as e:
        print(f"[FUNCIONARIOS] Erro ao buscar funcionários: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': 'Erro ao buscar funcionários', 'message': str(e)}), 500
@token_required
def buscar_nomes(payload):
    nome_parcial = request.args.get('nome', '')
    try:
        empresa_id = payload.get('company_id')
        response = tabela_funcionarios.query(
            KeyConditionExpression=Key('company_id').eq(empresa_id),
            FilterExpression=Attr('nome').contains(nome_parcial),
        )
        nomes = [funcionario['nome'] for funcionario in response['Items']]
        return jsonify(nomes)
    except Exception as e:
        print(f"Erro ao buscar nomes: {str(e)}")
        return jsonify({'error': 'Erro ao buscar nomes'}), 500

@routes.route('/enviar-espelho-email', methods=['POST', 'OPTIONS'])
def enviar_email_espelho():
    """Envia o espelho de ponto mensal por email usando Amazon SES."""
    if request.method == 'OPTIONS':
        return '', 200

    # Verificar token manualmente (mesmo padrão de /configuracoes — evita bloqueio do decorator no OPTIONS)
    token = None
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        token = auth_header.split(' ')[1]
    if not token:
        return jsonify({'error': 'Token ausente'}), 401
    payload = verify_token(token)
    if not payload:
        return jsonify({'error': 'Token inválido'}), 401

    try:
        import boto3
        from botocore.exceptions import ClientError

        data = request.get_json()
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400

        email_destino = data.get('email', '').strip()
        periodo = data.get('periodo', '')
        empresa_nome = data.get('empresa_nome', payload.get('empresa_nome', 'Empresa'))
        empresa_cnpj = data.get('empresa_cnpj', '')
        gerado_em = data.get('gerado_em', datetime.now().strftime('%d/%m/%Y %H:%M'))
        resumo_html = data.get('resumo_html', '')

        if not email_destino or '@' not in email_destino:
            return jsonify({'error': 'Email de destino inválido'}), 400
        if not periodo:
            return jsonify({'error': 'Período não informado'}), 400

        cnpj_linha = f'<p style="margin:2px 0;font-size:13px;color:#555;">CNPJ: {empresa_cnpj}</p>' if empresa_cnpj else ''

        html_body = f"""
        <div style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;padding:24px;background:#f9f9f9;border-radius:8px;">
          <div style="background:#1e40af;padding:20px 24px;border-radius:8px 8px 0 0;">
            <h2 style="color:white;margin:0;font-size:20px;">Espelho de Ponto Mensal</h2>
            <p style="color:rgba(255,255,255,0.8);margin:4px 0 0;font-size:14px;">{empresa_nome}</p>
            {cnpj_linha.replace('color:#555', 'color:rgba(255,255,255,0.7)')}
          </div>
          <div style="background:white;padding:20px 24px;border-radius:0 0 8px 8px;border:1px solid #e5e7eb;border-top:none;">
            <p style="margin:0 0 12px;font-size:14px;color:#374151;"><strong>Período:</strong> {periodo}</p>
            <p style="margin:0 0 16px;font-size:14px;color:#374151;"><strong>Gerado em:</strong> {gerado_em}</p>
            {resumo_html}
            <hr style="border:none;border-top:1px solid #e5e7eb;margin:20px 0;">
            <p style="font-size:12px;color:#9ca3af;margin:0;">
              Este relatório foi gerado automaticamente pelo sistema REGISTRA.PONTO.<br>
              Em caso de dúvidas, entre em contato com o administrador do sistema.
            </p>
          </div>
        </div>
        """

        ses_client = boto3.client('ses', region_name='us-east-1')
        ses_from = os.environ.get('SES_FROM_EMAIL', '')
        if not ses_from:
            return jsonify({'error': 'Remetente de email não configurado. Defina SES_FROM_EMAIL no .env do servidor.'}), 500

        ses_client.send_email(
            Source=ses_from,
            Destination={'ToAddresses': [email_destino]},
            Message={
                'Subject': {'Data': f'Espelho de Ponto — {empresa_nome} — {periodo}', 'Charset': 'UTF-8'},
                'Body': {
                    'Html': {'Data': html_body, 'Charset': 'UTF-8'},
                    'Text': {'Data': f'Espelho de Ponto\nEmpresa: {empresa_nome}\nPeríodo: {periodo}\nGerado em: {gerado_em}', 'Charset': 'UTF-8'},
                },
            },
        )

        print(f"[EMAIL] Espelho enviado para {email_destino} — período {periodo}")
        return jsonify({'success': True, 'message': f'Email enviado para {email_destino}'}), 200

    except Exception as e:
        print(f"[EMAIL] Erro ao enviar: {str(e)}")
        return jsonify({'error': f'Erro ao enviar email: {str(e)}'}), 500

@routes.route('/registros/<registro_id>/ajustar', methods=['POST', 'OPTIONS'])
@token_required
def ajustar_registro(payload, registro_id):
    """Cria um novo registro de ajuste vinculado ao original.
    O registro original recebe status AJUSTADO.
    O novo registro recebe status ATIVO e referência ao original.
    Justificativa obrigatória.
    """
    if request.method == 'OPTIONS':
        return '', 200

    _v = _viewer_readonly(payload)
    if _v: return _v

    data = request.get_json()
    logger.info(f"[AJUSTAR] registro_id={registro_id!r} payload={data}")
    if not data:
        return jsonify({'error': 'JSON inválido ou ausente'}), 400

    justificativa = (data.get('justificativa') or '').strip()
    if not justificativa:
        return jsonify({'error': 'Justificativa é obrigatória para ajustar um registro'}), 400

    nova_data_hora = data.get('data_hora')  # Nova data/hora corrigida
    novo_tipo = data.get('tipo')  # Tipo pode mudar (entrada/saída)

    if not nova_data_hora:
        return jsonify({'error': 'Nova data/hora é obrigatória'}), 400

    company_id = payload.get('company_id')
    if not company_id:
        return jsonify({'error': 'Company ID não encontrado no token'}), 400
    
    try:
        # Localizar o registro original
        composite_key = None
        parts = registro_id.split('_')
        if len(parts) < 2:
            return jsonify({'error': 'Formato de registro_id inválido'}), 400
        extracted_company_id = parts[0]
        remaining = '_'.join(parts[1:])
        if '#' in remaining:
            composite_key = remaining
        else:
            response = tabela_registros.query(
                KeyConditionExpression=Key('company_id').eq(company_id) & Key('employee_id#date_time').begins_with(f"{remaining}#")
            )
            items = response.get('Items', [])
            if not items:
                return jsonify({'error': 'Registro original não encontrado'}), 404
            composite_key = items[0].get('employee_id#date_time', None)
        
        if not composite_key:
            return jsonify({'error': 'Chave do registro não encontrada'}), 400
        
        if extracted_company_id != company_id:
            return jsonify({'error': 'Acesso negado'}), 403
        
        # Buscar registro original
        verify_response = tabela_registros.get_item(Key={
            'company_id': company_id,
            'employee_id#date_time': composite_key
        })
        if 'Item' not in verify_response:
            return jsonify({'error': 'Registro original não encontrado'}), 404
        
        registro_original = verify_response['Item']
        employee_id = registro_original.get('employee_id')
        tipo_final = novo_tipo or registro_original.get('type', registro_original.get('tipo', 'entrada'))
        
        # 1. Marcar registro original como INVALIDADO (preservado no histórico)
        _caller = payload.get('usuario_id', payload.get('email', 'admin'))
        _now = datetime.now().isoformat()
        _ajuste_id = str(uuid.uuid4())

        tabela_registros.update_item(
            Key={
                'company_id': company_id,
                'employee_id#date_time': composite_key
            },
            UpdateExpression=(
                'SET #status = :status, '
                'invalidado_por = :user, invalidado_em = :now, '
                'ajustado_por = :user, ajustado_em = :now, '
                'justificativa_ajuste = :justificativa, motivo = :justificativa, '
                'ajuste_id = :ajuste_id'
            ),
            ExpressionAttributeNames={'#status': 'status'},
            ExpressionAttributeValues={
                ':status': 'INVALIDADO',
                ':now': _now,
                ':user': _caller,
                ':justificativa': justificativa,
                ':ajuste_id': _ajuste_id,
            }
        )

        # 2. Criar novo registro vinculado ao original
        novo_id = str(uuid.uuid4())
        novo_sort_key = f"{employee_id}#{nova_data_hora}"

        novo_registro = {
            'company_id': company_id,
            'employee_id#date_time': novo_sort_key,
            'registro_id': novo_id,
            'employee_id': employee_id,
            'data_hora': nova_data_hora,
            'data_hora_calculo': nova_data_hora,
            'type': tipo_final,
            'method': 'AJUSTE',
            'status': 'ATIVO',
            'justificativa': justificativa,
            'registro_original_id': registro_original.get('registro_id', ''),
            'registro_original_key': composite_key,
            'ajuste_id': _ajuste_id,
            'ajustado_por': _caller,
            'ajustado_em': _now,
            'criado_em': _now,
            'funcionario_nome': registro_original.get('funcionario_nome', ''),
            'empresa_nome': registro_original.get('empresa_nome', '')
        }
        
        tabela_registros.put_item(Item=novo_registro)

        _log_audit(
            company_id=company_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=registro_id, action='ADJUST',
            before={'data_hora': registro_original.get('data_hora'), 'type': registro_original.get('type', registro_original.get('tipo')), 'status': 'ATIVO'},
            after={'data_hora': nova_data_hora, 'type': tipo_final, 'status': 'ATIVO', 'justificativa': justificativa},
            request=request,
            employee_id=employee_id or '',
            employee_name=registro_original.get('funcionario_nome', ''),
            reason=justificativa,
        )

        print(f"[AJUSTE REGISTRO] OK: original {composite_key} -> INVALIDADO. Novo: {novo_sort_key}")
        return jsonify({
            'success': True,
            'message': 'Registro ajustado com sucesso',
            'novo_registro_id': novo_id
        }), 200
    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({'error': 'Erro ao ajustar registro'}), 500


@routes.route('/registrar_ponto_manual', methods=['POST'])
@token_required
def registrar_ponto_manual(payload):
    _v = _viewer_readonly(payload)
    if _v: return _v
    data = request.get_json()
    if not data:
        return jsonify({'mensagem': 'JSON inválido ou ausente'}), 400
        
    employee_id = data.get('employee_id') or data.get('funcionario_id')
    data_hora = data.get('data_hora')  # Formato: 'YYYY-MM-DD HH:MM'
    tipo = data.get('tipo')  # opcional — inferido se ausente ou 'auto'
    justificativa = (data.get('justificativa') or '').strip()

    if not employee_id or not data_hora:
        return jsonify({'mensagem': 'Funcionário e data/hora são obrigatórios'}), 400
    
    if not justificativa:
        return jsonify({'mensagem': 'Justificativa é obrigatória para registro manual'}), 400
        
    # Verifica se o funcionário existe e se pertence à empresa do usuário
    empresa_nome = payload.get('empresa_nome')
    empresa_id = payload.get('company_id')
    # Tabela Employees usa company_id + id como chave composta
    response = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    funcionario = response.get('Item')
    if not funcionario:
        return jsonify({'mensagem': 'Funcionário não encontrado'}), 404
    
    # Verificar se funcionário está ativo (exclusão lógica)
    is_active = funcionario.get('is_active', funcionario.get('ativo', True))
    if not is_active:
        return jsonify({
            'mensagem': 'Funcionário inativo. Não é possível registrar ponto.',
            'deleted_at': funcionario.get('deleted_at')
        }), 403
        
    # Inferir tipo automaticamente quando não informado ou 'auto'
    if not tipo or tipo == 'auto':
        data_str_inf = data_hora.split(' ')[0]
        try:
            resp_inf = tabela_registros.query(
                KeyConditionExpression=(
                    Key('company_id').eq(empresa_id) &
                    Key('employee_id#date_time').begins_with(f"{employee_id}#{data_str_inf}")
                ),
                FilterExpression=Attr('status').eq('ATIVO') | Attr('status').not_exists(),
            )
            count_ativos = len(resp_inf.get('Items', []))
        except Exception:
            count_ativos = 0
        tipo_map = {0: 'entrada', 1: 'saida_almoco', 2: 'retorno_almoco', 3: 'saída'}
        tipo = tipo_map.get(count_ativos, 'revisao' if count_ativos >= 4 else 'entrada')

    id_registro = str(uuid.uuid4())

    # Tabela TimeRecords usa: company_id (HASH) + employee_id#date_time (RANGE)
    sort_key = f"{employee_id}#{data_hora}"
    
    # Buscar configurações da empresa
    config_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
    configuracoes = config_response.get('Item', {
        'tolerancia_atraso': 5,
        'hora_extra_entrada_antecipada': False,
        'arredondamento_horas_extras': '5',
        'intervalo_automatico': False,
        'duracao_intervalo': 60
    })

    # data_hora_calculo é sempre igual ao horário real da batida. O bônus de
    # tolerância para atrasos pequenos é aplicado apenas no cálculo de horas
    # trabalhadas (calculation_engine.calculate_tolerance_rounding_minutes),
    # nunca sobrescrevendo o horário exibido/gravado aqui.
    data_hora_calculo = data_hora

    # Preparar o registro base
    registro = {
        'company_id': empresa_id,           # Partition key
        'employee_id#date_time': sort_key,  # Sort key
        'registro_id': id_registro,
        'employee_id': employee_id,
        'data_hora': data_hora,             # Horário real exibido ao usuário
        'data_hora_calculo': data_hora_calculo,  # Horário arredondado para cálculos
        'type': tipo,  # Padronizado para 'type'
        'method': 'MANUAL',  # Método de registro manual
        'status': 'ATIVO',  # Status do registro
        'justificativa': justificativa,  # Justificativa obrigatória para registro manual
        'criado_por': payload.get('usuario_id', payload.get('email', 'admin')),
        'funcionario_nome': funcionario.get('nome', ''),
        'empresa_nome': empresa_nome
    }
    
    # Se for saída, calcular horas extras
    if tipo == 'saída':
        try:
            # Buscar configurações da empresa
            config_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
            
            configuracoes = config_response.get('Item', {
                'tolerancia_atraso': 5,
                'hora_extra_entrada_antecipada': False,
                'arredondamento_horas_extras': '5',
                'intervalo_automatico': False,
                'duracao_intervalo': 60
            })
            
            # Pegar horários esperados do funcionário
            try:
                data_registro = data_hora.split(' ')[0]
                target_date = datetime.strptime(data_registro, '%Y-%m-%d').date()
            except Exception:
                target_date = None

            if target_date:
                horario_entrada_esperado, horario_saida_esperado = get_schedule_for_date(funcionario, target_date, configuracoes)
            else:
                horario_entrada_esperado = funcionario.get('horario_entrada')
                horario_saida_esperado = funcionario.get('horario_saida')

            # Buscar registros do mesmo dia — query por chave composta (company_id + employee_id#date)
            data_registro = data_hora.split(' ')[0]  # YYYY-MM-DD
            response_registros = tabela_registros.query(
                KeyConditionExpression=(
                    Key('company_id').eq(empresa_id) &
                    Key('employee_id#date_time').begins_with(f"{employee_id}#{data_registro}")
                )
            )
            registros_do_dia = sorted(response_registros.get('Items', []), key=lambda x: x['data_hora'])
            
            if registros_do_dia and horario_entrada_esperado and horario_saida_esperado:
                # Pegar horários reais
                horario_entrada_real = registros_do_dia[0]['data_hora'].split(' ')[1][:5]  # HH:MM
                horario_saida_real = data_hora.split(' ')[1][:5]  # HH:MM
                
                # Calcular break real se manual (gap entre 1ª saída e 2ª entrada)
                loc_break_real = None
                loc_is_auto = resolve_interval_automatico(funcionario, configuracoes)
                if not loc_is_auto:
                    manual_entradas = []
                    manual_saidas = []
                    for r in registros_do_dia:
                        rt = str(r.get('type', r.get('tipo', ''))).lower()
                        rh = r.get('data_hora', '')
                        if rt in ('entrada', 'entry', 'in', 'check-in', 'checkin', 'e'):
                            manual_entradas.append(rh)
                        elif rt in ('saida', 'saída', 'exit', 'out', 'check-out', 'checkout', 's'):
                            manual_saidas.append(rh)
                    # Se há 2+ entradas e 1+ saída, gap = intervalo
                    if len(manual_saidas) >= 1 and len(manual_entradas) >= 2:
                        try:
                            bsd = datetime.strptime(manual_saidas[0], '%Y-%m-%d %H:%M:%S')
                            bed = datetime.strptime(manual_entradas[1], '%Y-%m-%d %H:%M:%S')
                            loc_break_real = int((bed - bsd).total_seconds() / 60)
                            if loc_break_real < 0:
                                loc_break_real = None
                        except:
                            pass
                
                loc_func_ti, loc_func_val = _emp_tem_intervalo(funcionario)
                loc_conta_entrada_antecipada = resolve_early_entry_overtime(funcionario, configuracoes)

                if loc_is_auto or loc_func_ti:
                    calculo = calculate_overtime(
                        horario_entrada_esperado,
                        horario_saida_esperado,
                        horario_entrada_real,
                        horario_saida_real,
                        configuracoes,
                        True,
                        loc_func_val if loc_func_ti else int(configuracoes.get('duracao_intervalo', 60)),
                        None,
                        loc_conta_entrada_antecipada
                    )
                else:
                    calculo = calculate_overtime(
                        horario_entrada_esperado,
                        horario_saida_esperado,
                        horario_entrada_real,
                        horario_saida_real,
                        configuracoes,
                        False,
                        configuracoes.get('duracao_intervalo', 60),
                        loc_break_real,
                        loc_conta_entrada_antecipada
                    )
                
                # Adicionar informações ao registro (apenas horas extras e trabalhadas)
                registro['horas_extras_minutos'] = calculo['horas_extras_minutos']
                registro['horas_trabalhadas_minutos'] = calculo['horas_trabalhadas_minutos']
                registro['horas_extras_formatado'] = format_minutes_to_time(calculo['horas_extras_minutos'])
        except Exception as e:
            print(f"Erro ao calcular horas extras no ponto manual: {str(e)}")
            # Continua o registro mesmo se falhar o cálculo
    
    # Salva no DynamoDB
    tabela_registros.put_item(Item=registro)

    _log_audit(
        company_id=empresa_id,
        user_id=payload.get('usuario_id', payload.get('email', '')),
        user_name=payload.get('user_name', payload.get('usuario_id', '')),
        entity='RECORD', entity_id=id_registro, action='CREATE',
        before=None,
        after={'employee_id': employee_id, 'data_hora': data_hora, 'type': tipo, 'method': 'MANUAL', 'justificativa': justificativa},
        request=request,
    )

    return jsonify({'mensagem': f'Ponto manual registrado como {tipo} com sucesso'}), 200


def _registros_do_periodo(empresa_id, employee_id, data_inicio, data_fim):
    """Registros ATIVOS do funcionário no período, agrupados por data (YYYY-MM-DD)."""
    key_cond = (
        Key('company_id').eq(empresa_id) &
        Key('employee_id#date_time').between(
            f"{employee_id}#{data_inicio} 00:00:00",
            f"{employee_id}#{data_fim} 23:59:59",
        )
    )
    itens = []
    kwargs = {'KeyConditionExpression': key_cond}
    while True:
        resp = tabela_registros.query(**kwargs)
        itens.extend(resp.get('Items', []))
        last = resp.get('LastEvaluatedKey')
        if not last:
            break
        kwargs['ExclusiveStartKey'] = last

    por_data = {}
    for item in itens:
        if item.get('status', 'ATIVO') == 'INVALIDADO':
            continue
        data_hora = str(item.get('data_hora', ''))
        por_data.setdefault(data_hora[:10], []).append(item)
    return por_data


def _data_br(iso):
    """'2026-11-03' -> '03/11/2026' (para textos de auditoria)."""
    a, m, d = iso.split('-')
    return f'{d}/{m}/{a}'


def _carregar_funcionario_ativo(empresa_id, employee_id):
    """Retorna (funcionario, resposta_de_erro). Garante pertencer à empresa e estar ativo."""
    resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    funcionario = resp.get('Item')
    if not funcionario:
        return None, (jsonify({'mensagem': 'Funcionário não encontrado'}), 404)
    if not funcionario.get('is_active', funcionario.get('ativo', True)):
        return None, (jsonify({'mensagem': 'Funcionário inativo. Não é possível registrar ponto.'}), 403)
    return funcionario, None


def _parse_periodo(data_inicio, data_fim):
    """Converte e valida o período. Retorna (dt_inicio, dt_fim, mensagem_erro)."""
    try:
        dt_inicio = datetime.strptime(data_inicio, '%Y-%m-%d').date()
        dt_fim = datetime.strptime(data_fim, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None, None, 'Formato de data inválido. Use YYYY-MM-DD'
    if dt_fim < dt_inicio:
        return None, None, 'A data final deve ser igual ou posterior à data inicial'
    if (dt_fim - dt_inicio).days + 1 > MAX_DIAS_LOTE:
        return None, None, f'Período máximo de {MAX_DIAS_LOTE} dias por lançamento'
    return dt_inicio, dt_fim, None


@routes.route('/ponto_lote/previa', methods=['GET'])
@token_required
def ponto_lote_previa(payload):
    """
    Prepara a grade do lançamento em lote: para cada dia do período devolve o horário
    previsto do funcionário e a situação atual (livre, já tem batidas, férias, atestado).
    """
    empresa_id = payload.get('company_id')
    employee_id = (request.args.get('employee_id') or '').strip()
    if not employee_id:
        return jsonify({'mensagem': 'employee_id é obrigatório'}), 400

    dt_inicio, dt_fim, erro = _parse_periodo(
        (request.args.get('data_inicio') or '').strip(),
        (request.args.get('data_fim') or '').strip(),
    )
    if erro:
        return jsonify({'mensagem': erro}), 400

    funcionario, erro_resp = _carregar_funcionario_ativo(empresa_id, employee_id)
    if erro_resp:
        return erro_resp

    configuracoes = tabela_configuracoes.get_item(Key={'company_id': empresa_id}).get('Item', {})
    por_data = _registros_do_periodo(
        empresa_id, employee_id, dt_inicio.strftime('%Y-%m-%d'), dt_fim.strftime('%Y-%m-%d')
    )
    hoje = datetime.now(ZoneInfo('America/Sao_Paulo')).date()

    dias = []
    atual = dt_inicio
    while atual <= dt_fim:
        data_str = atual.strftime('%Y-%m-%d')
        entrada_prev, saida_prev = get_schedule_for_date(funcionario, atual, configuracoes)
        registros = [r for r in por_data.get(data_str, []) if not is_declaracao(r)]
        tipos = {str(r.get('type', r.get('tipo', ''))).lower() for r in registros}

        if atual > hoje:
            situacao = 'futuro'
        elif 'ferias_folga' in tipos:
            situacao = 'ferias'
        elif 'atestado' in tipos:
            situacao = 'atestado'
        elif registros:
            situacao = 'com_batidas'
        else:
            situacao = 'livre'

        dias.append({
            'data': data_str,
            'dia_semana': DIAS_SEMANA_PT[atual.weekday()],
            'tem_escala': bool(entrada_prev and saida_prev),
            'entrada_prevista': entrada_prev,
            'saida_prevista': saida_prev,
            'situacao': situacao,
            'batidas_existentes': sorted(str(r.get('data_hora', ''))[11:16] for r in registros),
        })
        atual += timedelta(days=1)

    return jsonify({
        'funcionario': {'id': employee_id, 'nome': funcionario.get('nome', '')},
        'intervalo_automatico': resolve_interval_automatico(funcionario, configuracoes),
        'dias': dias,
    }), 200


@routes.route('/registrar_ponto_lote', methods=['POST'])
@token_required
def registrar_ponto_lote(payload):
    """
    Lança o ponto manual de vários dias de um funcionário de uma só vez.

    Body: {
      employee_id, justificativa,
      dias: [{ data: 'YYYY-MM-DD', batidas: ['08:00', '12:00', '13:00', '17:00'], substituir?: bool }]
    }
    Cada dia é independente: os que falharem na validação são devolvidos em `ignorados`
    com o motivo, e os demais são gravados.
    """
    _v = _viewer_readonly(payload)
    if _v:
        return _v
    data = request.get_json(silent=True)
    if not data:
        return jsonify({'mensagem': 'JSON inválido ou ausente'}), 400

    empresa_id = payload.get('company_id')
    employee_id = (data.get('employee_id') or '').strip()
    justificativa = (data.get('justificativa') or '').strip()
    dias_req = data.get('dias')

    if not employee_id:
        return jsonify({'mensagem': 'Selecione o funcionário'}), 400
    if len(justificativa) < 5:
        return jsonify({'mensagem': 'Informe a justificativa (mínimo de 5 caracteres)'}), 400
    if not isinstance(dias_req, list) or not dias_req:
        return jsonify({'mensagem': 'Nenhum dia informado'}), 400
    if len(dias_req) > MAX_DIAS_LOTE:
        return jsonify({'mensagem': f'Máximo de {MAX_DIAS_LOTE} dias por lançamento'}), 400

    funcionario, erro_resp = _carregar_funcionario_ativo(empresa_id, employee_id)
    if erro_resp:
        return erro_resp

    agora = datetime.now(ZoneInfo('America/Sao_Paulo'))
    hoje = agora.date()

    # Valida cada dia antes de tocar no banco
    validos = []
    ignorados = []
    datas_vistas = set()
    for item in dias_req:
        data_str = str((item or {}).get('data', '')).strip()
        try:
            dia = datetime.strptime(data_str, '%Y-%m-%d').date()
        except ValueError:
            ignorados.append({'data': data_str, 'motivo': 'Data inválida'})
            continue
        if data_str in datas_vistas:
            ignorados.append({'data': data_str, 'motivo': 'Dia repetido no lançamento'})
            continue
        datas_vistas.add(data_str)

        batidas, motivo = validar_batidas(item.get('batidas'))
        if motivo:
            ignorados.append({'data': data_str, 'motivo': motivo})
            continue
        if dia > hoje or (dia == hoje and batidas[-1] > agora.strftime('%H:%M')):
            ignorados.append({'data': data_str, 'motivo': 'Não é possível lançar horário no futuro'})
            continue
        validos.append({'data': data_str, 'batidas': batidas, 'substituir': bool(item.get('substituir'))})

    if not validos:
        return jsonify({
            'mensagem': 'Nenhum dia pôde ser lançado',
            'lancados': [],
            'ignorados': ignorados,
        }), 400

    datas = sorted(v['data'] for v in validos)
    existentes = _registros_do_periodo(empresa_id, employee_id, datas[0], datas[-1])

    lote_id = str(uuid.uuid4())
    criado_por = payload.get('usuario_id', payload.get('email', 'admin'))
    empresa_nome = payload.get('empresa_nome')
    lancados = []
    substituidos = []
    horarios_anteriores = []
    novos_registros = []
    chaves_invalidar = []

    for v in validos:
        registros_dia = [r for r in existentes.get(v['data'], []) if not is_declaracao(r)]
        tipos_dia = {str(r.get('type', r.get('tipo', ''))).lower() for r in registros_dia}
        if tipos_dia & {'ferias_folga', 'atestado'}:
            ignorados.append({'data': v['data'], 'motivo': 'Dia com férias/folga ou atestado — remova antes de lançar horários'})
            continue
        if registros_dia and not v['substituir']:
            ignorados.append({'data': v['data'], 'motivo': 'Dia já possui batidas (não foi alterado)'})
            continue
        if registros_dia:
            chaves_invalidar.extend(r['employee_id#date_time'] for r in registros_dia)
            substituidos.append(v['data'])
            antigos = sorted(str(r.get('data_hora', ''))[11:16] for r in registros_dia)
            horarios_anteriores.append(f"{_data_br(v['data'])}: {' · '.join(antigos)}")

        for hhmm, tipo in zip(v['batidas'], tipos_para_batidas(len(v['batidas']))):
            data_hora = f"{v['data']} {hhmm}:00"
            novos_registros.append({
                'company_id': empresa_id,
                'employee_id#date_time': f"{employee_id}#{data_hora}",
                'registro_id': str(uuid.uuid4()),
                'employee_id': employee_id,
                'data_hora': data_hora,
                'data_hora_calculo': data_hora,
                'type': tipo,
                'method': 'MANUAL',
                'status': 'ATIVO',
                'origem': 'manual_lote',
                'lote_id': lote_id,
                'justificativa': justificativa,
                'criado_por': criado_por,
                'funcionario_nome': funcionario.get('nome', ''),
                'empresa_nome': empresa_nome,
            })
        lancados.append({'data': v['data'], 'batidas': v['batidas']})

    if not lancados:
        return jsonify({
            'mensagem': 'Nenhum dia pôde ser lançado',
            'lancados': [],
            'ignorados': ignorados,
        }), 400

    # Invalida primeiro; se o novo horário coincidir com um antigo, o put_item o reativa.
    for chave in chaves_invalidar:
        tabela_registros.update_item(
            Key={'company_id': empresa_id, 'employee_id#date_time': chave},
            UpdateExpression='SET #st = :v, invalidado_por_lote = :l',
            ExpressionAttributeNames={'#st': 'status'},
            ExpressionAttributeValues={':v': 'INVALIDADO', ':l': lote_id},
        )
    with tabela_registros.batch_writer() as escritor:
        for registro in novos_registros:
            escritor.put_item(Item=registro)

    if lancados:
        _log_audit(
            company_id=empresa_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=f"{employee_id}#{lancados[0]['data']}",
            action='CREATE',
            before={'horarios_anteriores': horarios_anteriores} if horarios_anteriores else None,
            after={
                'type': 'ponto_manual_lote',
                'lote_id': lote_id,
                'dias': [f"{_data_br(l['data'])}: {' · '.join(l['batidas'])}" for l in lancados],
                'dias_substituidos': [_data_br(d) for d in substituidos],
                'justificativa': justificativa,
            },
            request=request,
            employee_id=employee_id,
            employee_name=funcionario.get('nome', ''),
            reason=justificativa,
        )

    return jsonify({
        'mensagem': f'Ponto lançado em {len(lancados)} dia(s)',
        'lote_id': lote_id,
        'lancados': lancados,
        'substituidos': substituidos,
        'ignorados': ignorados,
    }), 200


@routes.route('/registrar_ferias', methods=['POST'])
@token_required
def registrar_ferias(payload):
    data = request.get_json()
    if not data:
        return jsonify({'mensagem': 'JSON inválido ou ausente'}), 400

    employee_id  = (data.get('employee_id') or '').strip()
    data_inicio  = (data.get('data_inicio') or '').strip()   # YYYY-MM-DD
    data_fim     = (data.get('data_fim')    or '').strip()   # YYYY-MM-DD
    justificativa = (data.get('justificativa') or '').strip()

    if not employee_id or not data_inicio or not data_fim:
        return jsonify({'mensagem': 'employee_id, data_inicio e data_fim são obrigatórios'}), 400
    if not justificativa:
        return jsonify({'mensagem': 'Justificativa é obrigatória'}), 400

    empresa_id = payload.get('company_id')
    empresa_nome = payload.get('empresa_nome', '')

    funcionario_resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    funcionario = funcionario_resp.get('Item')
    if not funcionario:
        return jsonify({'mensagem': 'Funcionário não encontrado'}), 404
    if not funcionario.get('is_active', funcionario.get('ativo', True)):
        return jsonify({'mensagem': 'Funcionário inativo'}), 403

    try:
        dt_inicio = datetime.strptime(data_inicio, '%Y-%m-%d').date()
        dt_fim    = datetime.strptime(data_fim,    '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'mensagem': 'Formato de data inválido. Use YYYY-MM-DD'}), 400

    if dt_fim < dt_inicio:
        return jsonify({'mensagem': 'data_fim deve ser >= data_inicio'}), 400

    config_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
    configuracoes = config_response.get('Item', {})

    criado_por = payload.get('usuario_id', payload.get('email', 'admin'))
    criados = []
    pulados = []
    current = dt_inicio
    while current <= dt_fim:
        date_str = current.strftime('%Y-%m-%d')

        # Não marca férias/folga em dias que o funcionário não trabalha
        # (fim de semana sem escala, ou dia inativo na escala configurada).
        dia_entrada, dia_saida = get_schedule_for_date(funcionario, current, configuracoes)
        if not dia_entrada or not dia_saida:
            pulados.append(date_str)
            current += timedelta(days=1)
            continue

        data_hora = f"{date_str} 00:00:00"
        sort_key  = f"{employee_id}#{data_hora}"
        registro = {
            'company_id':           empresa_id,
            'employee_id#date_time': sort_key,
            'registro_id':          str(uuid.uuid4()),
            'employee_id':          employee_id,
            'data_hora':            data_hora,
            'type':                 'ferias_folga',
            'method':               'MANUAL',
            'status':               'ATIVO',
            'justificativa':        justificativa,
            'criado_por':           criado_por,
            'funcionario_nome':     funcionario.get('nome', ''),
            'empresa_nome':         empresa_nome,
        }
        tabela_registros.put_item(Item=registro)
        criados.append(date_str)
        current += timedelta(days=1)

    if criados:
        _log_audit(
            company_id=empresa_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=f"{employee_id}#{criados[0]}",
            action='CREATE',
            before=None,
            after={'type': 'ferias_folga', 'dias': criados, 'dias_nao_uteis_pulados': pulados, 'justificativa': justificativa},
            request=request,
            employee_id=employee_id,
            employee_name=funcionario.get('nome', ''),
            reason=justificativa,
        )

    return jsonify({
        'mensagem': f'Férias/Folga registradas para {len(criados)} dia(s)',
        'dias': criados,
        'dias_nao_uteis_pulados': pulados,
    }), 200


@routes.route('/registrar_atestado', methods=['POST'])
@token_required
def registrar_atestado(payload):
    employee_id   = (request.form.get('employee_id')   or '').strip()
    data_inicio   = (request.form.get('data_inicio')   or '').strip()   # YYYY-MM-DD
    dias_str      = (request.form.get('dias')          or '1').strip()
    justificativa = (request.form.get('justificativa') or '').strip()
    arquivo       = request.files.get('arquivo')

    if not employee_id or not data_inicio:
        return jsonify({'mensagem': 'employee_id e data_inicio são obrigatórios'}), 400
    if not justificativa:
        return jsonify({'mensagem': 'Justificativa é obrigatória'}), 400
    if not arquivo:
        return jsonify({'mensagem': 'Arquivo do atestado é obrigatório'}), 400

    _ALLOWED_EXTS   = {'.pdf', '.png', '.jpg', '.jpeg'}
    _MAX_ATESTADO_B = 15 * 1024 * 1024  # 15 MB

    ext = os.path.splitext(arquivo.filename or '')[1].lower()
    if ext not in _ALLOWED_EXTS:
        return jsonify({'mensagem': 'Formato inválido. Envie PDF, PNG, JPG ou JPEG'}), 400

    arquivo.seek(0, 2)
    file_size = arquivo.tell()
    arquivo.seek(0)
    if file_size > _MAX_ATESTADO_B:
        mb = file_size // (1024 * 1024)
        return jsonify({'mensagem': f'Arquivo excede 15 MB ({mb} MB recebido). Comprima o documento e tente novamente.'}), 400

    try:
        dias = max(1, int(dias_str))
    except ValueError:
        return jsonify({'mensagem': 'Número de dias inválido'}), 400

    empresa_id   = payload.get('company_id')
    empresa_nome = payload.get('empresa_nome', '')

    funcionario_resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    funcionario = funcionario_resp.get('Item')
    if not funcionario:
        return jsonify({'mensagem': 'Funcionário não encontrado'}), 404
    if not funcionario.get('is_active', funcionario.get('ativo', True)):
        return jsonify({'mensagem': 'Funcionário inativo'}), 403

    try:
        dt_inicio = datetime.strptime(data_inicio, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'mensagem': 'Formato de data inválido. Use YYYY-MM-DD'}), 400

    # Upload do atestado para S3
    ext = ext or '.pdf'
    s3_key = f"atestados/{empresa_id}/{employee_id}/{uuid.uuid4().hex}{ext}"
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp_file:
            tmp = tmp_file.name
            arquivo.save(tmp)
        atestado_s3_key = enviar_s3(tmp, s3_key, empresa_id)
        # Gera URL para resposta imediata (1h); a key persiste no DynamoDB para renovação futura
        atestado_url = generate_presigned_url(atestado_s3_key, expiration_seconds=3600) or ''
    except Exception as e:
        return jsonify({'mensagem': f'Erro ao fazer upload do atestado: {str(e)}'}), 500
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)

    criado_por = payload.get('usuario_id', payload.get('email', 'admin'))
    criados = []
    for i in range(dias):
        current = dt_inicio + timedelta(days=i)
        date_str = current.strftime('%Y-%m-%d')
        data_hora = f"{date_str} 00:00:00"
        sort_key  = f"{employee_id}#{data_hora}"
        registro = {
            'company_id':            empresa_id,
            'employee_id#date_time': sort_key,
            'registro_id':           str(uuid.uuid4()),
            'employee_id':           employee_id,
            'data_hora':             data_hora,
            'type':                  'atestado',
            'method':                'MANUAL',
            'status':                'ATIVO',
            'justificativa':         justificativa,
            'atestado_s3_key':       atestado_s3_key,
            'atestado_dias':         dias,
            'criado_por':            criado_por,
            'funcionario_nome':      funcionario.get('nome', ''),
            'empresa_nome':          empresa_nome,
        }
        tabela_registros.put_item(Item=registro)
        criados.append(date_str)

    if criados:
        _log_audit(
            company_id=empresa_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=f"{employee_id}#{criados[0]}",
            action='CREATE',
            before=None,
            after={'type': 'atestado', 'dias': criados, 'justificativa': justificativa, 'atestado_s3_key': atestado_s3_key},
            request=request,
            employee_id=employee_id,
            employee_name=funcionario.get('nome', ''),
            reason=justificativa,
        )

    return jsonify({
        'mensagem':    f'Atestado registrado para {len(criados)} dia(s)',
        'dias':        criados,
        'atestado_url': atestado_url,
    }), 200


@routes.route('/registrar_declaracao', methods=['POST'])
@token_required
def registrar_declaracao(payload):
    """
    Declaração de comparecimento: abona apenas o período declarado (ex.: consulta
    das 08:00 às 11:00). O funcionário bate o ponto normalmente no resto do dia.
    O anexo (foto/PDF da declaração) é opcional.
    """
    _v = _viewer_readonly(payload)
    if _v:
        return _v

    employee_id   = (request.form.get('employee_id')   or '').strip()
    data_str      = (request.form.get('data')          or '').strip()  # YYYY-MM-DD
    justificativa = (request.form.get('justificativa') or '').strip()
    arquivo       = request.files.get('arquivo')

    if not employee_id or not data_str:
        return jsonify({'mensagem': 'Funcionário e data são obrigatórios'}), 400
    if len(justificativa) < 5:
        return jsonify({'mensagem': 'Informe o motivo (ex.: consulta médica) com pelo menos 5 caracteres'}), 400

    hora_inicio, hora_fim, erro = validar_periodo(request.form.get('hora_inicio'), request.form.get('hora_fim'))
    if erro:
        return jsonify({'mensagem': erro}), 400

    try:
        dia = datetime.strptime(data_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'mensagem': 'Formato de data inválido. Use YYYY-MM-DD'}), 400
    if dia > datetime.now(ZoneInfo('America/Sao_Paulo')).date():
        return jsonify({'mensagem': 'Não é possível lançar declaração em data futura'}), 400

    empresa_id   = payload.get('company_id')
    empresa_nome = payload.get('empresa_nome', '')
    funcionario, erro_resp = _carregar_funcionario_ativo(empresa_id, employee_id)
    if erro_resp:
        return erro_resp

    existentes = _registros_do_periodo(empresa_id, employee_id, data_str, data_str).get(data_str, [])
    tipos_dia = {str(r.get('type', r.get('tipo', ''))).lower() for r in existentes}
    if tipos_dia & {'ferias_folga', 'atestado'}:
        return jsonify({'mensagem': 'Este dia já está como férias/folga ou atestado'}), 409
    declaracoes = declaracoes_ativas(existentes)
    if len(declaracoes) >= MAX_DECLARACOES_DIA:
        return jsonify({'mensagem': f'Máximo de {MAX_DECLARACOES_DIA} declarações por dia'}), 409
    ini_novo = int(hora_inicio[:2]) * 60 + int(hora_inicio[3:])
    fim_novo = int(hora_fim[:2]) * 60 + int(hora_fim[3:])
    for d in declaracoes:
        intervalo = intervalo_declaracao(d)
        if intervalo and ini_novo < intervalo[1] and fim_novo > intervalo[0]:
            return jsonify({'mensagem': f"Já existe uma declaração neste dia das {d.get('abono_inicio')} às {d.get('abono_fim')}"}), 409

    declaracao_s3_key = None
    if arquivo and arquivo.filename:
        ext = os.path.splitext(arquivo.filename)[1].lower()
        if ext not in {'.pdf', '.png', '.jpg', '.jpeg'}:
            return jsonify({'mensagem': 'Formato inválido. Envie PDF, PNG, JPG ou JPEG'}), 400
        arquivo.seek(0, 2)
        tamanho = arquivo.tell()
        arquivo.seek(0)
        if tamanho > 15 * 1024 * 1024:
            return jsonify({'mensagem': f'Arquivo excede 15 MB ({tamanho // (1024 * 1024)} MB recebido)'}), 400
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp_file:
                tmp = tmp_file.name
                arquivo.save(tmp)
            declaracao_s3_key = enviar_s3(tmp, f"declaracoes/{empresa_id}/{employee_id}/{uuid.uuid4().hex}{ext}", empresa_id)
        except Exception as e:
            return jsonify({'mensagem': f'Erro ao fazer upload da declaração: {str(e)}'}), 500
        finally:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)

    # 00:00:1N mantém a declaração fora da sequência de batidas do dia
    data_hora = f"{data_str} 00:00:{10 + len(declaracoes):02d}"
    registro = {
        'company_id':            empresa_id,
        'employee_id#date_time': f"{employee_id}#{data_hora}",
        'registro_id':           str(uuid.uuid4()),
        'employee_id':           employee_id,
        'data_hora':             data_hora,
        'type':                  TIPO_DECLARACAO,
        'method':                'MANUAL',
        'status':                'ATIVO',
        'abono_inicio':          hora_inicio,
        'abono_fim':             hora_fim,
        'abono_minutos':         fim_novo - ini_novo,
        'justificativa':         justificativa,
        'criado_por':            payload.get('usuario_id', payload.get('email', 'admin')),
        'funcionario_nome':      funcionario.get('nome', ''),
        'empresa_nome':          empresa_nome,
    }
    if declaracao_s3_key:
        registro['declaracao_s3_key'] = declaracao_s3_key
    tabela_registros.put_item(Item=registro)

    _log_audit(
        company_id=empresa_id,
        user_id=payload.get('usuario_id', payload.get('email', '')),
        user_name=payload.get('user_name', payload.get('usuario_id', '')),
        entity='RECORD', entity_id=registro['registro_id'], action='CREATE',
        before=None,
        after={'type': TIPO_DECLARACAO, 'data': data_str, 'abono_inicio': hora_inicio, 'abono_fim': hora_fim,
               'justificativa': justificativa, 'declaracao_s3_key': declaracao_s3_key},
        request=request,
        employee_id=employee_id,
        employee_name=funcionario.get('nome', ''),
        reason=justificativa,
    )

    return jsonify({
        'mensagem': f'Declaração lançada: {hora_inicio} às {hora_fim}',
        'registro_id': registro['registro_id'],
    }), 200


@routes.route('/remover_especial', methods=['DELETE'])
@token_required
def remover_especial(payload):
    """Remove (invalida) registros de férias/folga ou atestado de um funcionário num intervalo."""
    data = request.get_json()
    if not data:
        return jsonify({'mensagem': 'JSON inválido ou ausente'}), 400

    employee_id = (data.get('employee_id') or '').strip()
    data_inicio = (data.get('data_inicio') or '').strip()
    data_fim    = (data.get('data_fim')    or data_inicio).strip()
    tipo        = (data.get('tipo')        or 'ambos').strip()  # ferias_folga | atestado | ambos

    if not employee_id or not data_inicio:
        return jsonify({'mensagem': 'employee_id e data_inicio são obrigatórios'}), 400

    empresa_id = payload.get('company_id')

    try:
        dt_inicio = datetime.strptime(data_inicio, '%Y-%m-%d').date()
        dt_fim    = datetime.strptime(data_fim,    '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'mensagem': 'Formato de data inválido. Use YYYY-MM-DD'}), 400

    tipos_alvo = {'ferias_folga', 'atestado'} if tipo == 'ambos' else {tipo}

    func_resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    func_nome = func_resp.get('Item', {}).get('nome', '') if func_resp.get('Item') else ''

    removidos = []
    current = dt_inicio
    while current <= dt_fim:
        date_str  = current.strftime('%Y-%m-%d')
        data_hora = f"{date_str} 00:00:00"
        sort_key  = f"{employee_id}#{data_hora}"

        try:
            resp = tabela_registros.get_item(
                Key={'company_id': empresa_id, 'employee_id#date_time': sort_key}
            )
            item = resp.get('Item')
            if item and item.get('type') in tipos_alvo and item.get('status') != 'INVALIDADO':
                tabela_registros.update_item(
                    Key={'company_id': empresa_id, 'employee_id#date_time': sort_key},
                    UpdateExpression='SET #st = :v',
                    ExpressionAttributeNames={'#st': 'status'},
                    ExpressionAttributeValues={':v': 'INVALIDADO'},
                )
                removidos.append(date_str)
        except Exception as e:
            print(f"[remover_especial] Erro em {date_str}: {e}")

        current += timedelta(days=1)

    if removidos:
        _log_audit(
            company_id=empresa_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=f"{employee_id}#{removidos[0]}",
            action='INVALIDATE',
            before={'type': tipo, 'dias': removidos, 'status': 'ATIVO'},
            after={'status': 'INVALIDADO', 'dias': removidos},
            request=request,
            employee_id=employee_id,
            employee_name=func_nome,
            reason=f'Remoção de {tipo} via gestor ({len(removidos)} dia(s))',
        )

    return jsonify({
        'mensagem': f'{len(removidos)} dia(s) removido(s)',
        'dias': removidos,
    }), 200


@routes.route('/atestado/substituir', methods=['PUT'])
@token_required
def substituir_atestado(payload):
    """Substitui o arquivo de um atestado já registrado."""
    employee_id = (request.form.get('employee_id') or '').strip()
    data_str    = (request.form.get('data')        or '').strip()  # YYYY-MM-DD
    arquivo     = request.files.get('arquivo')

    if not employee_id or not data_str:
        return jsonify({'mensagem': 'employee_id e data são obrigatórios'}), 400
    if not arquivo:
        return jsonify({'mensagem': 'Arquivo é obrigatório'}), 400

    _ALLOWED_EXTS   = {'.pdf', '.png', '.jpg', '.jpeg'}
    _MAX_ATESTADO_B = 15 * 1024 * 1024

    ext = os.path.splitext(arquivo.filename or '')[1].lower()
    if ext not in _ALLOWED_EXTS:
        return jsonify({'mensagem': 'Formato inválido. Envie PDF, PNG, JPG ou JPEG'}), 400

    arquivo.seek(0, 2)
    file_size = arquivo.tell()
    arquivo.seek(0)
    if file_size > _MAX_ATESTADO_B:
        mb = file_size // (1024 * 1024)
        return jsonify({'mensagem': f'Arquivo excede 15 MB ({mb} MB)'}), 400

    empresa_id = payload.get('company_id')
    data_hora  = f"{data_str} 00:00:00"
    sort_key   = f"{employee_id}#{data_hora}"

    func_resp_sub = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': employee_id})
    func_nome_sub = func_resp_sub.get('Item', {}).get('nome', '') if func_resp_sub.get('Item') else ''

    resp = tabela_registros.get_item(
        Key={'company_id': empresa_id, 'employee_id#date_time': sort_key}
    )
    item = resp.get('Item')
    if not item or item.get('type') != 'atestado':
        return jsonify({'mensagem': 'Atestado não encontrado para esta data'}), 404

    # Identificador do lote: todos os dias do mesmo atestado compartilham a mesma key
    old_s3_key  = item.get('atestado_s3_key') or item.get('atestado_url') or ''
    atestado_dias = max(1, int(item.get('atestado_dias', 1)))

    new_s3_key = f"atestados/{empresa_id}/{employee_id}/{uuid.uuid4().hex}{ext}"
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp_file:
            tmp = tmp_file.name
            arquivo.save(tmp)
        new_s3_key = enviar_s3(tmp, new_s3_key, empresa_id)
        new_url    = generate_presigned_url(new_s3_key, expiration_seconds=3600) or ''
    except Exception as e:
        return jsonify({'mensagem': f'Erro ao fazer upload: {str(e)}'}), 500
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)

    # Atualizar todos os dias do lote: varre janela de atestado_dias dias antes e depois
    # e substitui qualquer registro do mesmo employee que referencie a mesma key antiga.
    dt_ref = datetime.strptime(data_str, '%Y-%m-%d').date()
    atualizados = []
    for delta in range(-(atestado_dias - 1), atestado_dias):
        candidate = dt_ref + timedelta(days=delta)
        c_str  = candidate.strftime('%Y-%m-%d')
        c_hora = f"{c_str} 00:00:00"
        c_key  = f"{employee_id}#{c_hora}"
        try:
            c_resp = tabela_registros.get_item(
                Key={'company_id': empresa_id, 'employee_id#date_time': c_key}
            )
            c_item = c_resp.get('Item')
            if not c_item or c_item.get('type') != 'atestado':
                continue
            c_old = c_item.get('atestado_s3_key') or c_item.get('atestado_url') or ''
            if c_old != old_s3_key:
                continue
            tabela_registros.update_item(
                Key={'company_id': empresa_id, 'employee_id#date_time': c_key},
                UpdateExpression='SET atestado_s3_key = :k REMOVE atestado_url',
                ExpressionAttributeValues={':k': new_s3_key},
            )
            atualizados.append(c_str)
        except Exception:
            pass

    if atualizados:
        _log_audit(
            company_id=empresa_id,
            user_id=payload.get('usuario_id', payload.get('email', '')),
            user_name=payload.get('user_name', payload.get('usuario_id', '')),
            entity='RECORD', entity_id=f"{employee_id}#{data_str}",
            action='EDIT',
            before={'atestado_s3_key': old_s3_key, 'dias': atualizados},
            after={'atestado_s3_key': new_s3_key, 'dias': atualizados},
            request=request,
            employee_id=employee_id,
            employee_name=func_nome_sub,
            reason='Substituição de documento de atestado',
        )

    return jsonify({
        'mensagem': f'Arquivo substituído em {len(atualizados)} dia(s)',
        'dias': sorted(atualizados),
        'atestado_url': new_url,
    }), 200


@routes.route('/registros_protegido', methods=['GET'])
@token_required
def listar_registros_protegido(payload):
    company_id = payload.get("company_id")
    response = tabela_registros.query(
        KeyConditionExpression=Key('company_id').eq(company_id)
    )
    registros = response.get('Items', [])
    return jsonify(registros)

@routes.route('/login', methods=['POST', 'OPTIONS'])
def login():
    """Login exclusivo para empresas usando credenciais da tabela UserCompany."""
    if request.method == 'OPTIONS':
        return jsonify({}), 200

    from utils.auth import verify_password, get_secret_key
    from services.permissions import calculate_permissions
    from services.audit_service import log_event as _log_event
    import datetime
    import jwt

    try:
        data = request.get_json(force=True, silent=True)
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400

        usuario_id = (data.get('usuario_id') or '').strip()
        senha = data.get('senha') or ''

        if not usuario_id or not senha:
            return jsonify({'error': 'usuario_id e senha são obrigatórios'}), 400

        # Buscar usuário via GSI user_id-index (O(1)) com fallback para scan
        usuario = None
        try:
            gsi_resp = tabela_usuarioempresa.query(
                IndexName='user_id-index',
                KeyConditionExpression=Key('user_id').eq(usuario_id),
            )
            items = gsi_resp.get('Items', [])
            if items:
                usuario = items[0]
        except Exception:
            pass  # GSI ainda não criado — fallback para scan

        if usuario is None:
            scan_resp = tabela_usuarioempresa.scan(
                FilterExpression=Attr('user_id').eq(usuario_id)
            )
            items = scan_resp.get('Items', [])
            if items:
                usuario = items[0]

        if not usuario:
            return jsonify({'error': 'Login ou senha incorretos'}), 401

        # Verificar conta ativa (campo adicionado pela migration)
        if usuario.get('active') is False:
            return jsonify({'error': 'Conta desativada. Entre em contato com o administrador.'}), 403

        # Verificar senha (prioriza hash bcrypt)
        _plaintext_migration = False
        if usuario.get('senha_hash'):
            if not verify_password(senha, usuario['senha_hash']):
                return jsonify({'error': 'Login ou senha incorretos'}), 401
        elif usuario.get('senha'):
            import hmac as _hmac
            if not _hmac.compare_digest(senha.encode('utf-8'), usuario['senha'].encode('utf-8')):
                return jsonify({'error': 'Login ou senha incorretos'}), 401
            _plaintext_migration = True
        else:
            return jsonify({'error': 'Login ou senha incorretos'}), 401

        company_id   = usuario.get('company_id', '')
        user_id      = usuario['user_id']
        role         = usuario.get('role') or 'OWNER'
        user_name    = usuario.get('name') or usuario.get('empresa_nome', '')
        empresa_nome = usuario.get('empresa_nome', '')
        overrides    = usuario.get('permissions', {'add': [], 'remove': []})
        permissions  = calculate_permissions(role, overrides)

        # Migrar senha plaintext para bcrypt (best-effort, fire-and-forget)
        if _plaintext_migration:
            try:
                from utils.auth import hash_password as _hp
                tabela_usuarioempresa.update_item(
                    Key={'company_id': company_id, 'user_id': user_id},
                    UpdateExpression='SET senha_hash = :h REMOVE senha',
                    ExpressionAttributeValues={':h': _hp(senha)},
                )
            except Exception:
                pass

        # Atualizar last_login (fire-and-forget)
        try:
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            tabela_usuarioempresa.update_item(
                Key={'company_id': company_id, 'user_id': user_id},
                UpdateExpression='SET last_login = :ll',
                ExpressionAttributeValues={':ll': now_iso},
            )
        except Exception:
            pass

        from utils.auth import cookie_kwargs
        secret_key = get_secret_key()
        jti_empresa = str(uuid.uuid4())
        token = jwt.encode({
            'usuario_id':   user_id,
            'user_id':      user_id,
            'company_id':   company_id,
            'empresa_nome': empresa_nome,
            'role':         role,
            'permissions':  permissions,
            'user_name':    user_name,
            'tipo':         'empresa',
            'jti':          jti_empresa,
            'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=12)
        }, secret_key, algorithm="HS256")

        _log_event(
            company_id=company_id, user_id=user_id, user_name=user_name,
            entity='USER', entity_id=user_id, action='LOGIN',
            before=None, after=None, request=request,
        )

        resp = jsonify({
            'token':        token,
            'tipo':         'empresa',
            'usuario_id':   user_id,
            'user_id':      user_id,
            'empresa_nome': empresa_nome,
            'company_id':   company_id,
            'role':         role,
            'permissions':  permissions,
            'user_name':    user_name,
        })
        resp.set_cookie('session_token', value=token, **cookie_kwargs(max_age=12 * 3600))
        return resp

    except Exception as e:
        logger.error(f"Erro no login empresa: {type(e).__name__}")
        return jsonify({'error': 'Erro interno ao processar login'}), 500

# ========== AUTH UTILITÁRIOS ==========

@routes.route('/me', methods=['GET', 'OPTIONS'])
def me():
    """Retorna payload do usuário autenticado (cookie ou Bearer). Usado na inicialização do SPA."""
    from utils.auth import token_required as _tr
    if request.method == 'OPTIONS':
        return '', 200
    token = request.cookies.get('session_token')
    if not token:
        auth_h = request.headers.get('Authorization', '')
        if auth_h.startswith('Bearer '):
            token = auth_h.split(' ', 1)[1]
    if not token:
        return jsonify({'error': 'Token ausente'}), 401
    from utils.auth import verify_token, is_token_blacklisted
    payload = verify_token(token)
    if not payload:
        return jsonify({'error': 'Token inválido'}), 401
    jti = payload.get('jti')
    if jti and is_token_blacklisted(jti):
        return jsonify({'error': 'Token revogado'}), 401
    tipo = payload.get('tipo', 'empresa')
    if tipo == 'funcionario':
        return jsonify({
            'tipo': 'funcionario',
            'funcionario_id': payload.get('funcionario_id'),
            'company_id': payload.get('company_id'),
            'nome': payload.get('nome'),
        })
    return jsonify({
        'tipo': tipo,
        'usuario_id': payload.get('user_id') or payload.get('usuario_id'),
        'company_id': payload.get('company_id'),
        'empresa_nome': payload.get('empresa_nome'),
        'role': payload.get('role'),
        'permissions': payload.get('permissions', []),
        'user_name': payload.get('user_name'),
    })


@routes.route('/logout', methods=['POST', 'OPTIONS'])
def logout():
    """Invalida o token atual (blacklist) e limpa o cookie de sessão."""
    if request.method == 'OPTIONS':
        return '', 200
    from utils.auth import cookie_kwargs, verify_token, blacklist_token, is_token_blacklisted
    token = request.cookies.get('session_token')
    if not token:
        auth_h = request.headers.get('Authorization', '')
        if auth_h.startswith('Bearer '):
            token = auth_h.split(' ', 1)[1]
    if token:
        payload = verify_token(token)
        if payload:
            jti = payload.get('jti')
            exp = payload.get('exp', 0)
            if jti:
                blacklist_token(jti, float(exp))
    resp = jsonify({'message': 'Logout realizado com sucesso'})
    kw = cookie_kwargs(max_age=0)
    resp.set_cookie('session_token', value='', **kw)
    return resp


@routes.route('/auth/refresh', methods=['POST', 'OPTIONS'])
def refresh_token():
    """Renova o JWT de empresa sem exigir nova senha.

    Usado pelo kiosk 24/7 — chamado a cada 6h para garantir que o JWT nunca
    expire enquanto o tablet estiver em uso. Só funciona com tokens válidos
    (não expirados) do tipo 'empresa'.
    """
    if request.method == 'OPTIONS':
        return '', 200

    from utils.auth import verify_token, cookie_kwargs

    auth_h = request.headers.get('Authorization', '')
    token = None
    if auth_h.startswith('Bearer '):
        token = auth_h.split(' ', 1)[1]
    if not token:
        token = request.cookies.get('session_token')
    if not token:
        return jsonify({'error': 'Token ausente'}), 401

    payload = verify_token(token)
    if not payload:
        return jsonify({'error': 'Token inválido ou expirado — faça login novamente'}), 401

    tipo = payload.get('tipo')
    if tipo not in ('empresa', 'funcionario'):
        return jsonify({'error': 'Refresh disponível apenas para contas de empresa ou funcionário'}), 403

    secret_key = get_secret_key()
    new_jti = str(uuid.uuid4())

    if tipo == 'funcionario':
        # Reconsulta o funcionário (não confia só no JWT antigo) — pega
        # must_change_password/is_active atualizados, evita renovar sessão de
        # quem foi desativado ou teve a senha redefinida pelo RH nesse meio-tempo.
        funcionario_id = payload.get('funcionario_id')
        company_id = payload.get('company_id')
        resp_item = tabela_funcionarios.get_item(Key={'company_id': company_id, 'id': funcionario_id})
        funcionario = resp_item.get('Item')
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado — faça login novamente'}), 401
        if not funcionario.get('is_active', funcionario.get('ativo', True)):
            return jsonify({'error': 'Funcionário inativo. Contate o RH.'}), 403

        new_token = jwt.encode({
            'funcionario_id': funcionario['id'],
            'nome':           funcionario['nome'],
            'empresa_nome':   funcionario.get('empresa_nome', ''),
            'company_id':     funcionario['company_id'],
            'cargo':          funcionario.get('cargo', ''),
            'tipo':           'funcionario',
            'jti':            new_jti,
            'exp':            datetime.utcnow() + timedelta(hours=24),
        }, secret_key, algorithm="HS256")

        resp = jsonify({'token': new_token, 'must_change_password': funcionario.get('must_change_password', False)})
        resp.set_cookie('session_token', value=new_token, **cookie_kwargs(max_age=24 * 3600))
        return resp

    # tipo == 'empresa' — emite novo JWT preservando todos os claims originais
    new_token = jwt.encode({
        'usuario_id':   payload.get('usuario_id', ''),
        'user_id':      payload.get('user_id', ''),
        'company_id':   payload['company_id'],
        'empresa_nome': payload.get('empresa_nome', ''),
        'role':         payload.get('role', ''),
        'permissions':  payload.get('permissions', []),
        'user_name':    payload.get('user_name', ''),
        'tipo':         'empresa',
        'jti':          new_jti,
        'exp':          datetime.utcnow() + timedelta(hours=12),
    }, secret_key, algorithm="HS256")

    resp = jsonify({'token': new_token})
    resp.set_cookie('session_token', value=new_token, **cookie_kwargs(max_age=12 * 3600))
    return resp


# ========== DADOS DA EMPRESA (nome e CNPJ) ==========
@routes.route('/empresa/dados', methods=['GET', 'PUT', 'OPTIONS'])
def empresa_dados():
    """Lê e atualiza empresa_nome e cnpj diretamente na tabela UserCompany."""
    if request.method == 'OPTIONS':
        return '', 200

    token = None
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        token = auth_header.split(' ')[1]
    if not token:
        return jsonify({'error': 'Token ausente'}), 401
    payload = verify_token(token)
    if not payload:
        return jsonify({'error': 'Token inválido'}), 401

    usuario_id = payload.get('usuario_id')
    company_id = payload.get('company_id')

    if request.method == 'GET':
        try:
            resp = tabela_usuarioempresa.get_item(
                Key={'company_id': company_id, 'user_id': usuario_id}
            )
            item = resp.get('Item', {})
            return jsonify({
                'empresa_nome_display': item.get('empresa_nome_display', item.get('empresa_nome', '')),
                'empresa_cnpj': item.get('empresa_cnpj', ''),
            }), 200
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # PUT
    try:
        data = request.get_json() or {}
        empresa_nome_display = data.get('empresa_nome_display', '').strip()
        empresa_cnpj = data.get('empresa_cnpj', '').strip()

        # Chave composta: company_id (PK) + user_id (SK)
        tabela_usuarioempresa.update_item(
            Key={'company_id': company_id, 'user_id': usuario_id},
            UpdateExpression='SET empresa_nome_display = :nome, empresa_cnpj = :cnpj',
            ExpressionAttributeValues={':nome': empresa_nome_display, ':cnpj': empresa_cnpj},
        )

        print(f"[EMPRESA/DADOS] Atualizado company_id={company_id} user_id={usuario_id}")
        return jsonify({'success': True}), 200

    except Exception as e:
        print(f"[EMPRESA/DADOS] Erro: {e}")
        return jsonify({'error': str(e)}), 500


# Add CORS support to the cadastrar_usuario_empresa route
@routes.route('/cadastrar_usuario_empresa', methods=['POST', 'OPTIONS'])
def cadastrar_usuario_empresa():
    # OPTIONS é tratado automaticamente pelo Flask-CORS
    if request.method == 'OPTIONS':
        return '', 200
    
    from utils.auth import hash_password
    import re
    
    try:
        # ✅ CORREÇÃO: Usar request.get_json() em vez de request.json
        data = request.get_json()
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400
            
        usuario_id = data.get('usuario_id')
        email = data.get('email')
        empresa_nome = data.get('empresa_nome')
        senha = data.get('senha')
        
        if not all([usuario_id, email, empresa_nome, senha]):
            return jsonify({'error': 'Campos obrigatórios ausentes'}), 400
        
        # Validação de formato de email
        email_regex = r'^[\w\.-]+@[\w\.-]+\.\w{2,}$'
        
        if not re.match(email_regex, email):
            return jsonify({'error': 'Email inválido'}), 400
        
        # Gerar empresa_id primeiro
        empresa_id = str(uuid.uuid4())
        senha_hash = hash_password(senha)
        
        # Verifica se email já existe (verificar unicidade)
        try:
            response = tabela_usuarioempresa.scan(
                FilterExpression=Attr('email').eq(email)
            )
            if response.get('Items'):
                return jsonify({'error': 'Email já cadastrado'}), 400
        except Exception:
            raise
        
        # Inserir na tabela UserCompany (usa company_id + user_id como chaves)
        tabela_usuarioempresa.put_item(Item={
            'company_id': empresa_id,  # Partition key
            'user_id': usuario_id,     # Sort key
            'email': email,
            'empresa_nome': empresa_nome,
            'senha_hash': senha_hash,
            'data_criacao': datetime.now().isoformat()
        })
        
        return jsonify({'success': True, 'usuario_id': usuario_id, 'empresa_id': empresa_id}), 201
        
    except Exception as e:
        print(f"Erro ao cadastrar usuário empresa: {str(e)}")
        return jsonify({'error': str(e)}), 500

@routes.route('/funcionario/login', methods=['POST', 'OPTIONS'])
def login_funcionario():
    """
    Login para funcionários (para app mobile)
    Requer: funcionario_id (id do funcionário) e senha
    Retorna: token JWT com funcionario_id, nome, empresa_id
    """
    if request.method == 'OPTIONS':
        return '', 200
    
    from utils.auth import verify_password, get_secret_key
    import datetime
    import jwt
    
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400

        funcionario_id = (data.get('funcionario_id') or data.get('id') or '').strip()
        senha = data.get('senha') or ''

        if not funcionario_id or not senha:
            return jsonify({'error': 'ID do funcionário e senha são obrigatórios'}), 400

        # Busca via GSI id-index (O(1), sem precisar que o app saiba a empresa —
        # o formulário de login do funcionário só pede ID+senha). O 'id' é único
        # DENTRO de cada empresa (dedup na criação), mas duas empresas diferentes
        # podem ter funcionários com o mesmo id (ex: "joao.silva" nas duas) — por
        # isso a GSI pode retornar mais de um candidato, e desambiguamos pela senha.
        candidatos = []
        try:
            gsi_resp = tabela_funcionarios.query(
                IndexName='id-index',
                KeyConditionExpression=Key('id').eq(funcionario_id),
            )
            candidatos = gsi_resp.get('Items', [])
        except Exception as e:
            logger.error(f"[LOGIN FUNC] GSI id-index indisponível, usando scan: {type(e).__name__}")
            try:
                scan_resp = tabela_funcionarios.scan(FilterExpression=Attr('id').eq(funcionario_id))
                candidatos = scan_resp.get('Items', [])
            except Exception as e2:
                logger.error(f"[LOGIN FUNC] Erro ao buscar funcionário: {type(e2).__name__}")
                candidatos = []

        funcionario = None
        for candidato in candidatos:
            if verify_password(senha, candidato.get('senha_hash', '')):
                funcionario = candidato
                break

        if not funcionario:
            return jsonify({'error': 'ID ou senha inválidos'}), 401

        # Verificar se funcionário está ativo (exclusão lógica)
        is_active = funcionario.get('is_active', funcionario.get('ativo', True))
        if not is_active:
            return jsonify({'error': 'Acesso negado. Funcionário inativo. Contate o RH.'}), 403

        # Verificar se tem senha cadastrada
        if not funcionario.get('senha_hash'):
            return jsonify({'error': 'Funcionário não tem acesso configurado. Contate o RH.'}), 403

        # Senha já validada no loop de desambiguação de candidatos acima.

        # Gerar token JWT
        from utils.auth import cookie_kwargs
        secret_key = get_secret_key()
        jti_func = str(uuid.uuid4())
        token = jwt.encode({
            'funcionario_id': funcionario['id'],
            'nome': funcionario['nome'],
            'empresa_nome': funcionario.get('empresa_nome', ''),
            'company_id': funcionario['company_id'],
            'cargo': funcionario.get('cargo', ''),
            'tipo': 'funcionario',
            'jti': jti_func,
            'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=24)
        }, secret_key, algorithm="HS256")

        resp = jsonify({
            'token': token,
            'funcionario': {
                'id': funcionario['id'],
                'nome': funcionario['nome'],
                'cargo': funcionario.get('cargo', ''),
                'email': funcionario.get('email', ''),
                'horario_entrada': funcionario.get('horario_entrada', ''),
                'horario_saida': funcionario.get('horario_saida', ''),
                'must_change_password': funcionario.get('must_change_password', False),
            }
        })
        resp.set_cookie('session_token', value=token, **cookie_kwargs(max_age=24 * 3600))
        return resp, 200
        
    except Exception as e:
        logger.error(f"[LOGIN FUNC] Erro no login: {type(e).__name__}")
        return jsonify({'error': 'Erro interno ao processar login'}), 500

@routes.route('/funcionario/registros', methods=['GET'])
@token_required
def meus_registros(payload):
    """
    Endpoint para funcionário ver seus próprios registros
    Requer token de funcionário
    """
    try:
        # Verificar se é um token de funcionário
        tipo = payload.get('tipo')
        if tipo != 'funcionario':
            return jsonify({'error': 'Acesso permitido apenas para funcionários'}), 403
        
        funcionario_id = payload.get('funcionario_id')
        empresa_id = payload.get('company_id')
        
        # Parâmetros de filtro
        data_inicio = request.args.get('inicio')
        data_fim = request.args.get('fim')
        
        print(f"[MEUS REGISTROS] Buscando registros de {funcionario_id}")
        
        # Scan paginado por company_id; filtragem de data e employee via normalizer
        # (remove o between do DynamoDB que causava missing records em formato T e
        #  o begins_with que excluía records com employee_id em campos explícitos)
        registros = []
        _qry_kw: dict = {'KeyConditionExpression': Key('company_id').eq(empresa_id)}
        while True:
            _resp = tabela_registros.query(**_qry_kw)
            registros.extend(_resp.get('Items', []))
            _last = _resp.get('LastEvaluatedKey')
            if not _last:
                break

        # Filtrar por funcionário e data via normalizer canônico (case-insensitive)
        registros = _norm_filtrar(
            registros,
            start_date=data_inicio or None,
            end_date=data_fim or None,
            employee_id=funcionario_id,
            ignorar_invalidos=False,
        )

        # Ordenar por data (mais recente primeiro)
        registros = sorted(registros, key=lambda x: x.get('employee_id#date_time', ''), reverse=True)

        print(f"[MEUS REGISTROS] Encontrados {len(registros)} registros (scan paginado)")
        
        return jsonify({'registros': registros}), 200

    except Exception as e:
        print(f"[MEUS REGISTROS] Erro: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@routes.route('/funcionario/alterar-senha', methods=['POST', 'OPTIONS'])
@token_required
def alterar_senha_funcionario(payload):
    """Funcionário altera sua própria senha."""
    if request.method == 'OPTIONS':
        return '', 200
    from utils.auth import verify_password, hash_password
    try:
        if payload.get('tipo') != 'funcionario':
            return jsonify({'error': 'Acesso permitido apenas para funcionários'}), 403

        data = request.get_json() or {}
        senha_atual = data.get('senha_atual', '')
        nova_senha = data.get('nova_senha', '')

        if not senha_atual or not nova_senha:
            return jsonify({'error': 'senha_atual e nova_senha são obrigatórios'}), 400
        if len(nova_senha) < 6:
            return jsonify({'error': 'Nova senha deve ter pelo menos 6 caracteres'}), 400

        funcionario_id = payload.get('funcionario_id')
        company_id = payload.get('company_id')

        resp = tabela_funcionarios.get_item(
            Key={'company_id': company_id, 'id': funcionario_id}
        )
        funcionario = resp.get('Item')
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404

        if not verify_password(senha_atual, funcionario.get('senha_hash', '')):
            return jsonify({'error': 'Senha atual incorreta'}), 401

        novo_hash = hash_password(nova_senha)
        tabela_funcionarios.update_item(
            Key={'company_id': company_id, 'id': funcionario_id},
            UpdateExpression='SET senha_hash = :h, must_change_password = :f REMOVE senha_temporaria_plain',
            ExpressionAttributeValues={':h': novo_hash, ':f': False}
        )
        return jsonify({'message': 'Senha alterada com sucesso'}), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@routes.route('/funcionarios/<funcionario_id>/redefinir-senha', methods=['PUT', 'OPTIONS'])
@token_required
def redefinir_senha_funcionario(payload, funcionario_id):
    """Empresa redefine senha de um funcionário, gerando senha temporária."""
    if request.method == 'OPTIONS':
        return '', 200
    from utils.auth import hash_password
    import secrets, string
    try:
        if payload.get('tipo') != 'empresa':
            return jsonify({'error': 'Acesso permitido apenas para a empresa'}), 403

        company_id = payload.get('company_id')

        resp = tabela_funcionarios.get_item(
            Key={'company_id': company_id, 'id': funcionario_id}
        )
        funcionario = resp.get('Item')
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404

        chars = string.ascii_letters + string.digits
        senha_temp = ''.join(secrets.choice(chars) for _ in range(8))
        novo_hash = hash_password(senha_temp)

        # senha_temporaria_plain fica salva em texto puro até o funcionário trocar a
        # senha (must_change_password volta a False), quando alterar_senha_funcionario
        # apaga o campo. Decisão consciente do usuário, ciente de que reverte a política
        # anterior de nunca persistir senha em texto puro (ver histórico de senha_original).
        tabela_funcionarios.update_item(
            Key={'company_id': company_id, 'id': funcionario_id},
            UpdateExpression='SET senha_hash = :h, must_change_password = :t, senha_temporaria_plain = :p',
            ExpressionAttributeValues={':h': novo_hash, ':t': True, ':p': senha_temp}
        )

        # Sempre o id, nunca o campo 'login' — login_funcionario autentica pelo id (GSI
        # id-index). 'login' é resquício de cadastros antigos e pode divergir do id real,
        # o que travava o funcionário com "ID ou senha inválidos" ao usar o valor errado.
        return jsonify({'login': funcionario_id, 'senha_temporaria': senha_temp}), 200

    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@routes.route('/horarios', methods=['GET', 'OPTIONS'])
@token_required
def listar_horarios_preset(payload):
    """Lista horários pré-definidos da empresa"""
    try:
        empresa_id = payload.get('company_id')
        
        # Buscar configurações da empresa (tabela tem apenas company_id como chave)
        response = tabela_configuracoes.get_item(
            Key={'company_id': empresa_id}
        )
        
        config_item = response.get('Item', {})
        horarios = config_item.get('horarios_preset', [])
        
        # Garantir que é uma lista
        if not isinstance(horarios, list):
            horarios = []

        # Normalizar estrutura para compatibilidade
        horarios = [normalize_preset_schedule(h) for h in horarios]
        
        # Ordenar por nome
        horarios = sorted(horarios, key=lambda x: x.get('nome', ''))
        
        return jsonify(horarios)
    except Exception as e:
        print(f"Erro ao listar horários: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@routes.route('/horarios/funcionarios', methods=['GET'])
@token_required
def listar_horarios_por_funcionarios(payload):
    """
    Lista horários pré-definidos usados pelos funcionários da empresa
    Busca a coluna pred_hora de todos os funcionários
    """
    try:
        empresa_id = payload.get('company_id')
        
        # Fazer scan na tabela de Employees para encontrar todos os funcionários da empresa
        response = tabela_funcionarios.query(
            KeyConditionExpression=Key('company_id').eq(empresa_id)
        )
        
        funcionarios = response.get('Items', [])
        
        # Extrair todos os valores únicos de pred_hora
        presets_usados = set()
        for func in funcionarios:
            if 'pred_hora' in func and func['pred_hora']:
                presets_usados.add(func['pred_hora'])
        
        # Converter para lista ordenada
        presets_list = sorted(list(presets_usados))
        
        print(f"[DEBUG] Presets usados por funcionários: {presets_list}")
        
        return jsonify(presets_list)
    except Exception as e:
        print(f"Erro ao listar horários de funcionários: {str(e)}")
        return jsonify({'error': str(e)}), 500


@routes.route('/horarios/funcionarios/sem-preset', methods=['GET'])
@token_required
def listar_funcionarios_sem_preset(payload):
    """
    Lista funcionarios sem horario pre-definido (pred_hora vazio)
    """
    try:
        empresa_id = payload.get('company_id')

        response = tabela_funcionarios.query(
            KeyConditionExpression=Key('company_id').eq(empresa_id)
        )
        funcionarios = response.get('Items', [])

        sem_preset = []
        for func in funcionarios:
            pred_hora = (func.get('pred_hora') or '').strip()
            if pred_hora:
                continue
            sem_preset.append({
                'id': func.get('id'),
                'nome': func.get('nome'),
                'cargo': func.get('cargo', ''),
            })

        return jsonify(sem_preset)
    except Exception as e:
        print(f"Erro ao listar funcionarios sem preset: {str(e)}")
        return jsonify({'error': str(e)}), 500


@routes.route('/horarios/aplicar', methods=['POST'])
@token_required
def aplicar_horario_preset(payload):
    """
    Aplica um horario pre-definido a funcionarios selecionados
    Body: {"nome": "Horario X", "funcionarios": ["id1", "id2"]}
    """
    try:
        empresa_id = payload.get('company_id')
        data = request.get_json() or {}

        nome = (data.get('nome') or '').strip()
        funcionarios = data.get('funcionarios') or []

        if not nome or not isinstance(funcionarios, list) or not funcionarios:
            return jsonify({'error': 'nome e funcionarios sao obrigatorios'}), 400

        presets = _get_company_presets(empresa_id)
        preset = _find_preset_by_name(presets, nome)
        if not preset:
            return jsonify({'error': f'Horario "{nome}" nao encontrado'}), 404

        updated = 0
        for func_id in funcionarios:
            try:
                resp = tabela_funcionarios.get_item(Key={'company_id': empresa_id, 'id': func_id})
                func_item = resp.get('Item')
                if not func_item:
                    continue
                _apply_preset_to_employee(func_item, preset)
                tabela_funcionarios.put_item(Item=func_item)
                updated += 1
            except Exception as e:
                print(f"[HORARIOS] Falha ao aplicar preset em {func_id}: {e}")

        return jsonify({'success': True, 'updated': updated}), 200
    except Exception as e:
        print(f"Erro ao aplicar horario preset: {str(e)}")
        return jsonify({'error': str(e)}), 500

@routes.route('/horarios/<nome_horario>', methods=['GET'])
@token_required
def obter_horario_por_nome(nome_horario, payload):
    """
    Retorna os horários (entrada e saída) para um nome de preset
    Busca em ConfigCompany na coluna de presets
    """
    try:
        empresa_id = payload.get('company_id')
        
        # Buscar configuração de horários da empresa
        response = tabela_configuracoes.get_item(
            Key={'company_id': empresa_id}
        )
        
        config_item = response.get('Item', {})
        horarios = config_item.get('horarios_preset', [])
        
        # Procurar pelo nome
        horario_encontrado = next((h for h in horarios if h['nome'] == nome_horario), None)
        if horario_encontrado:
            horario_encontrado = normalize_preset_schedule(horario_encontrado)
        
        if horario_encontrado:
            return jsonify({
                'nome': horario_encontrado['nome'],
                'horario_entrada': horario_encontrado.get('horario_entrada'),
                'horario_saida': horario_encontrado.get('horario_saida'),
                'horarios': horario_encontrado.get('horarios')
            })
        else:
            return jsonify({'error': f'Horário "{nome_horario}" não encontrado'}), 404
    except Exception as e:
        print(f"Erro ao obter horário: {str(e)}")
        return jsonify({'error': str(e)}), 500

@routes.route('/horarios', methods=['POST'])
@token_required
def criar_horario_preset(payload):
    """
    Cria e salva um horário pré-definido para a empresa
    """
    try:
        empresa_id = payload.get('company_id')
        data = request.get_json()
        
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400
        
        nome = data.get('nome')  # ex: "Padrão"
        horario_entrada = data.get('horario_entrada')  # ex: "08:00"
        horario_saida = data.get('horario_saida')  # ex: "17:00"
        horarios_payload = data.get('horarios')
        
        if not nome:
            return jsonify({'error': 'nome é obrigatório'}), 400

        # Validar formato HH:MM
        import re
        time_pattern = r'^([01]\d|2[0-3]):([0-5]\d)$'

        if isinstance(horarios_payload, dict) and horarios_payload:
            for day_name, day_data in horarios_payload.items():
                if not isinstance(day_data, dict):
                    return jsonify({'error': f'Estrutura inválida para {day_name}'}), 400
                ativo = day_data.get('ativo', True)
                entrada = day_data.get('entrada')
                saida = day_data.get('saida')
                if ativo:
                    if not entrada or not saida:
                        return jsonify({'error': f'Entrada e saída obrigatórias para {day_name}'}), 400
                    if not re.match(time_pattern, entrada) or not re.match(time_pattern, saida):
                        return jsonify({'error': f'Formato inválido em {day_name}. Use HH:MM'}), 400
                else:
                    if entrada or saida:
                        return jsonify({'error': f'{day_name} está inativo e não deve ter horário'}), 400
        elif horario_entrada and horario_saida:
            if not re.match(time_pattern, horario_entrada) or not re.match(time_pattern, horario_saida):
                return jsonify({'error': 'Formato de horário inválido. Use HH:MM'}), 400
            horarios_payload = build_pt_schedule_from_legacy(horario_entrada, horario_saida)
        else:
            return jsonify({'error': 'horarios ou horario_entrada/horario_saida são obrigatórios'}), 400
        
        # Buscar configuração existente ou criar nova
        response = tabela_configuracoes.get_item(
            Key={'company_id': empresa_id}
        )
        
        config_item = response.get('Item', {})
        horarios = config_item.get('horarios_preset', [])
        
        # Garantir que é uma lista
        if not isinstance(horarios, list):
            horarios = []
        
        # Verificar se horário com esse nome já existe
        horario_existente = next((h for h in horarios if h['nome'] == nome), None)
        
        entrada_legacy, saida_legacy = get_first_active_times(horarios_payload)

        if horario_existente:
            # Atualizar horário existente
            horario_existente['horarios'] = horarios_payload
            horario_existente['horario_entrada'] = entrada_legacy
            horario_existente['horario_saida'] = saida_legacy
        else:
            # Adicionar novo horário
            horario_id = str(uuid.uuid4())
            horarios.append({
                'id': horario_id,
                'nome': nome,
                'horarios': horarios_payload,
                'horario_entrada': entrada_legacy,
                'horario_saida': saida_legacy,
                'data_criacao': datetime.now().isoformat()
            })
        
        # Atualizar apenas o campo horarios_preset no item existente
        tabela_configuracoes.update_item(
            Key={'company_id': empresa_id},
            UpdateExpression='SET horarios_preset = :hp, updated_at = :ua',
            ExpressionAttributeValues={
                ':hp': horarios,
                ':ua': datetime.now().isoformat()
            }
        )
        
        print(f"[HORARIOS] Horário '{nome}' salvo com sucesso para empresa {empresa_id}")
        
        return jsonify({
            'success': True,
            'nome': nome,
            'horario_entrada': entrada_legacy,
            'horario_saida': saida_legacy,
            'horarios': horarios_payload
        }), 201
        
    except Exception as e:
        print(f"Erro ao criar horário preset: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@routes.route('/horarios/<nome_horario>', methods=['DELETE', 'OPTIONS'])
@token_required
def excluir_horario_preset(payload, nome_horario):
    if request.method == 'OPTIONS':
        return '', 200
    """
    Exclui um horário pré-definido da empresa
    """
    try:
        from urllib.parse import unquote
        nome_horario = unquote(nome_horario or '')
        empresa_id = payload.get('company_id')
        
        # Buscar configuração existente
        response = tabela_configuracoes.get_item(
            Key={'company_id': empresa_id}
        )
        
        config_item = response.get('Item', {})
        horarios = config_item.get('horarios_preset', [])
        
        # Garantir que é uma lista
        if not isinstance(horarios, list):
            horarios = []
        
        # Filtrar para remover o horário
        horarios_filtrados = []
        for h in horarios:
            if not isinstance(h, dict):
                horarios_filtrados.append(h)
                continue
            if h.get('nome') != nome_horario:
                horarios_filtrados.append(h)
        
        if len(horarios_filtrados) == len(horarios):
            return jsonify({'error': f'Horário "{nome_horario}" não encontrado'}), 404
        
        # Atualizar apenas o campo horarios_preset
        tabela_configuracoes.update_item(
            Key={'company_id': empresa_id},
            UpdateExpression='SET horarios_preset = :hp, updated_at = :ua',
            ExpressionAttributeValues={
                ':hp': horarios_filtrados,
                ':ua': datetime.now().isoformat()
            }
        )
        
        print(f"[HORARIOS] Horário '{nome_horario}' excluído com sucesso para empresa {empresa_id}")
        
        return jsonify({
            'success': True,
            'message': f'Horário "{nome_horario}" excluído com sucesso'
        }), 200
        
    except Exception as e:
        print(f"Erro ao excluir horário preset: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

# ========== CONFIGURAÇÕES DA EMPRESA ==========
@routes.route('/configuracoes', methods=['GET', 'PUT', 'OPTIONS'])
def configuracoes_empresa():
    """Gerencia configurações da empresa (GET/PUT)"""
    # Tratar OPTIONS primeiro (CORS preflight)
    if request.method == 'OPTIONS':
        return '', 200
    
    # Verificar token para GET e PUT
    token = None
    if 'Authorization' in request.headers:
        auth_header = request.headers['Authorization']
        if auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]
    
    if not token:
        return jsonify({'error': 'Token ausente'}), 401
    
    payload = verify_token(token)
    if not payload:
        return jsonify({'error': 'Token inválido'}), 401
    
    empresa_id = payload.get('company_id')
    print(f"[CONFIGURACOES] Company ID: {empresa_id}")
    
    if not empresa_id:
        return jsonify({'error': 'Company ID não encontrado no token'}), 401
    
    # GET - Obter configurações
    if request.method == 'GET':
        try:
            # Buscar configurações
            print(f"[CONFIGURACOES] Buscando configurações para empresa: {empresa_id}")
            response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
            
            if 'Item' in response:
                config_data = response['Item']
                # Se tem configurações salvas, não é primeiro acesso
                # Verificar se tem o campo first_configuration_completed
                is_first_access = not config_data.get('first_configuration_completed', False)
                config_data['is_first_access'] = is_first_access
                print(f"[CONFIGURACOES] Configurações encontradas. first_configuration_completed: {config_data.get('first_configuration_completed')}, is_first_access: {is_first_access}")
                return jsonify(config_data), 200
            else:
                # Retornar configurações padrão com flag de primeiro acesso
                configuracoes_padrao = {
                    'company_id': empresa_id,
                    'tolerancia_atraso': 5,  # 5 minutos
                    'hora_extra_entrada_antecipada': False,
                    'arredondamento_horas_extras': '5',  # 5, 10, 15 ou 'exato'
                    'intervalo_automatico': False,
                    'duracao_intervalo': 60,  # minutos
                    'compensar_saldo_horas': False,
                    'is_first_access': True  # Indica que é primeiro acesso
                }
                return jsonify(configuracoes_padrao), 200
                
        except Exception as e:
            print(f"Erro ao obter configurações: {str(e)}")
            return jsonify({'error': str(e)}), 500
    
    # PUT - Atualizar configurações
    elif request.method == 'PUT':
        try:
            data = request.get_json()
            
            tolerancia_atraso = data.get('tolerancia_atraso', 5)
            hora_extra_entrada_antecipada = data.get('hora_extra_entrada_antecipada', False)
            arredondamento_horas_extras = data.get('arredondamento_horas_extras', '5')
            intervalo_automatico = data.get('intervalo_automatico', False)
            duracao_intervalo = data.get('duracao_intervalo', 60)
            compensar_saldo_horas = data.get('compensar_saldo_horas', False)
            intervalo_padrao_global = data.get('intervalo_padrao_global')  # None = não aplicar

            # Dados da empresa para relatórios
            empresa_nome_display = data.get('empresa_nome_display', '').strip()
            empresa_cnpj = data.get('empresa_cnpj', '').strip()

            # Novos campos de geolocalização
            latitude_empresa = data.get('latitude_empresa')
            longitude_empresa = data.get('longitude_empresa')
            raio_permitido = data.get('raio_permitido', 100)  # metros
            exigir_localizacao = data.get('exigir_localizacao', False)
            
            # Validações
            if not isinstance(tolerancia_atraso, int) or tolerancia_atraso < 0:
                return jsonify({'error': 'Tolerância de atraso deve ser um número inteiro positivo'}), 400
            
            if arredondamento_horas_extras not in ['5', '10', '15', 'exato']:
                return jsonify({'error': 'Arredondamento deve ser 5, 10, 15 ou exato'}), 400
            
            if not isinstance(duracao_intervalo, int) or duracao_intervalo < 0:
                return jsonify({'error': 'Duração do intervalo deve ser um número inteiro positivo'}), 400
            
            # Validar geolocalização
            if exigir_localizacao and (latitude_empresa is None or longitude_empresa is None):
                return jsonify({'error': 'Latitude e longitude são obrigatórias quando geolocalização está ativa'}), 400
            
            if raio_permitido and (not isinstance(raio_permitido, int) or raio_permitido < 0):
                return jsonify({'error': 'Raio permitido deve ser um número inteiro positivo'}), 400
            
            # Buscar configuração existente para preservar campos não enviados
            # (ex: horarios_preset, latitude, longitude, etc.)
            existing_response = tabela_configuracoes.get_item(Key={'company_id': empresa_id})
            config_item = existing_response.get('Item', {'company_id': empresa_id})
            
            # Atualizar apenas os campos enviados pelo frontend
            config_item['tolerancia_atraso'] = tolerancia_atraso
            config_item['hora_extra_entrada_antecipada'] = hora_extra_entrada_antecipada
            config_item['arredondamento_horas_extras'] = arredondamento_horas_extras
            config_item['intervalo_automatico'] = intervalo_automatico
            config_item['duracao_intervalo'] = duracao_intervalo
            config_item['compensar_saldo_horas'] = compensar_saldo_horas
            config_item['exigir_localizacao'] = exigir_localizacao
            config_item['raio_permitido'] = raio_permitido
            config_item['data_atualizacao'] = datetime.now().isoformat()
            config_item['first_configuration_completed'] = True
            if empresa_nome_display:
                config_item['empresa_nome_display'] = empresa_nome_display
            if empresa_cnpj:
                config_item['empresa_cnpj'] = empresa_cnpj
            
            # Adicionar coordenadas se fornecidas
            if latitude_empresa is not None:
                config_item['latitude_empresa'] = Decimal(str(float(latitude_empresa)))
            if longitude_empresa is not None:
                config_item['longitude_empresa'] = Decimal(str(float(longitude_empresa)))
            
            # Salvar valor do intervalo_padrao_global nas configurações (para exibir na UI)
            if intervalo_padrao_global is not None:
                config_item['intervalo_padrao_global'] = int(intervalo_padrao_global)

            # Salvar configurações (preserva campos existentes como horarios_preset)
            tabela_configuracoes.put_item(Item=config_item)

            # Aplicar intervalo_padrao_global aos funcionários sem intervalo definido
            funcionarios_atualizados = 0
            if intervalo_padrao_global is not None:
                intervalo_int = int(intervalo_padrao_global)
                query_kwargs = {
                    'KeyConditionExpression': Key('company_id').eq(empresa_id)
                }
                done = False
                start_key = None
                while not done:
                    if start_key:
                        query_kwargs['ExclusiveStartKey'] = start_key
                    resp_q = tabela_funcionarios.query(**query_kwargs)
                    for emp in resp_q.get('Items', []):
                        emp_id = emp.get('id')
                        if not emp_id:
                            continue
                        # Pular horário variável
                        if emp.get('horario_variavel') is True:
                            continue
                        # Pular se já tem intervalo_padrao_minutos definido (inclusive 0)
                        if emp.get('intervalo_padrao_minutos') is not None:
                            continue
                        try:
                            tabela_funcionarios.update_item(
                                Key={'company_id': empresa_id, 'id': emp_id},
                                UpdateExpression='SET intervalo_padrao_minutos = :v',
                                ExpressionAttributeValues={':v': intervalo_int}
                            )
                            funcionarios_atualizados += 1
                            print(f"[CONFIGURACOES] Atualizado funcionário {emp_id} -> intervalo={intervalo_int}")
                        except Exception as e_upd:
                            print(f"[CONFIGURACOES] Erro ao atualizar funcionário {emp_id}: {str(e_upd)}")
                    start_key = resp_q.get('LastEvaluatedKey')
                    if not start_key:
                        done = True
                print(f"[CONFIGURACOES] intervalo_padrao_global={intervalo_int} aplicado a {funcionarios_atualizados} funcionário(s)")

            response_data = {
                'success': True,
                'tolerancia_atraso': tolerancia_atraso,
                'hora_extra_entrada_antecipada': hora_extra_entrada_antecipada,
                'arredondamento_horas_extras': arredondamento_horas_extras,
                'intervalo_automatico': intervalo_automatico,
                'duracao_intervalo': duracao_intervalo,
                'compensar_saldo_horas': compensar_saldo_horas,
                'exigir_localizacao': exigir_localizacao,
                'raio_permitido': raio_permitido,
                'funcionarios_atualizados': funcionarios_atualizados,
            }
            
            if latitude_empresa is not None:
                response_data['latitude_empresa'] = latitude_empresa
            if longitude_empresa is not None:
                response_data['longitude_empresa'] = longitude_empresa
            
            return jsonify(response_data), 200
            
        except Exception as e:
            print(f"Erro ao atualizar configurações: {str(e)}")
            return jsonify({'error': str(e)}), 500

@routes.route('/company/update-location', methods=['POST', 'OPTIONS'])
@token_required
def update_company_location(payload):
    """
    Atualiza a localização da empresa (latitude, longitude, raio permitido).
    Usado pelo painel web para definir onde a empresa está localizada.
    """
    if request.method == 'OPTIONS':
        return '', 200
    
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400
        
        company_id = payload.get('company_id')
        
        # Validar campos obrigatórios
        company_lat = data.get('company_lat')
        company_lng = data.get('company_lng')
        raio_permitido = data.get('raio_permitido', 100)
        exigir_localizacao = data.get('exigir_localizacao', True)
        
        if company_lat is None or company_lng is None:
            return jsonify({'error': 'Latitude e longitude são obrigatórias'}), 400
        
        # Validar tipos e ranges
        try:
            company_lat = float(company_lat)
            company_lng = float(company_lng)
            raio_permitido = int(raio_permitido)
            exigir_localizacao = bool(exigir_localizacao)
        except (ValueError, TypeError):
            return jsonify({'error': 'Valores inválidos para lat/lng/raio'}), 400
        
        # Validar ranges geográficos
        if not (-90 <= company_lat <= 90):
            return jsonify({'error': 'Latitude deve estar entre -90 e 90'}), 400
        if not (-180 <= company_lng <= 180):
            return jsonify({'error': 'Longitude deve estar entre -180 e 180'}), 400
        if raio_permitido < 10 or raio_permitido > 5000:
            return jsonify({'error': 'Raio deve estar entre 10m e 5000m'}), 400
        
        print(f"[UPDATE LOCATION] Atualizando localização para company_id: {company_id}")
        print(f"[UPDATE LOCATION] Lat: {company_lat}, Lng: {company_lng}, Raio: {raio_permitido}m")
        
        # Buscar configuração existente
        response = tabela_configuracoes.get_item(
            Key={'company_id': company_id}
        )
        
        config_item = response.get('Item', {})
        if not config_item:
            # Criar nova configuração
            config_item = {
                'company_id': company_id,
                'tolerancia_atraso': 5,
                'hora_extra_entrada_antecipada': False,
                'arredondamento_horas_extras': '5',
                'intervalo_automatico': False,
                'duracao_intervalo': 60,
                'compensar_saldo_horas': False
            }
        
        # Atualizar campos de localização (converter para Decimal para DynamoDB)
        # Salvamos tanto nomes legados quanto os novos nomes para compatibilidade
        config_item['company_lat'] = Decimal(str(company_lat))
        config_item['company_lng'] = Decimal(str(company_lng))
        config_item['latitude'] = Decimal(str(company_lat))
        config_item['longitude'] = Decimal(str(company_lng))
        # Raio em metros - manter nome legado e novo nome solicitado
        config_item['raio_permitido'] = raio_permitido
        config_item['raio_permitido_metros'] = raio_permitido
        config_item['exigir_localizacao'] = exigir_localizacao
        config_item['setup_completed'] = True
        
        # Salvar no DynamoDB
        tabela_configuracoes.put_item(Item=config_item)
        
        print(f"[UPDATE LOCATION] Localização salva com sucesso")
        
        return jsonify({
            'success': True,
            'company_lat': float(company_lat),
            'company_lng': float(company_lng),
            'raio_permitido': raio_permitido,
            'exigir_localizacao': exigir_localizacao,
            'message': 'Localização atualizada com sucesso'
        }), 200
        
    except Exception as e:
        print(f"[UPDATE LOCATION] Erro: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@routes.route('/proximo_tipo', methods=['GET', 'OPTIONS'])
@token_required
def get_proximo_tipo(payload):
    """
    Retorna o próximo tipo de registro (entrada/saida) para o funcionário autenticado.
    Baseado no ÚLTIMO registro do dia atual — alterna ENTRADA → SAÍDA → ENTRADA → SAÍDA.
    """
    if request.method == 'OPTIONS':
        return '', 200

    funcionario_id = payload.get('funcionario_id')
    company_id = payload.get('company_id')

    if not funcionario_id or not company_id:
        return jsonify({'error': 'Token inválido'}), 401

    hoje = datetime.now(ZoneInfo('America/Sao_Paulo')).strftime('%Y-%m-%d')

    try:
        resp = tabela_registros.query(
            KeyConditionExpression=(
                Key('company_id').eq(company_id) &
                Key('employee_id#date_time').begins_with(f"{funcionario_id}#{hoje}")
            )
        )
        registros = sorted(resp.get('Items', []), key=lambda x: x.get('employee_id#date_time', ''))
        registros = [
            r for r in registros
            if (r.get('status') or 'ATIVO').upper() not in ('INVALIDADO', 'AJUSTADO')
        ]
    except Exception as e:
        print(f"[PROXIMO_TIPO] Erro ao consultar registros: {e}")
        registros = []

    if not registros:
        proximo = 'entrada'
        label = 'Entrada'
    else:
        ultimo = registros[-1]
        ultimo_tipo = (ultimo.get('type') or ultimo.get('tipo') or '').lower()
        if ultimo_tipo in ('saida', 'saída', 'saida_almoco', 'saida_antecipada'):
            proximo = 'entrada'
            label = 'Entrada'
        else:
            proximo = 'saida'
            label = 'Saída'

    return jsonify({
        'proximo_tipo': proximo,
        'proximo_tipo_label': label,
        'total_registros_hoje': len(registros),
    }), 200


@routes.route('/registrar_ponto_localizacao', methods=['POST', 'OPTIONS'])
@token_required
def registrar_ponto_localizacao(payload):
    """
    Registra ponto do funcionário usando validação por geolocalização (sem reconhecimento facial).
    Valida se o funcionário está dentro do raio permitido da empresa.
    """
    if request.method == 'OPTIONS':
        return '', 200
    
    from geolocation_utils import validar_localizacao, formatar_distancia
    import uuid
    from datetime import datetime
    
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'JSON inválido ou ausente'}), 400
        
        # Dados do funcionário (do token)
        funcionario_id = payload.get('funcionario_id')
        company_id = payload.get('company_id')
        funcionario_nome = payload.get('nome', '')
        
        if not funcionario_id or not company_id:
            return jsonify({'error': 'Token inválido'}), 401
        
        # Dados da localização do usuário
        user_lat = data.get('user_lat') or data.get('latitude')
        user_lng = data.get('user_lng') or data.get('longitude')
        tipo_solicitado = data.get('tipo', 'entrada')  # tipo enviado pelo client (pode ser sobrescrito)
        provider = data.get('provider') or data.get('source') or data.get('is_gps')
        
        if user_lat is None or user_lng is None:
            return jsonify({'error': 'Localização do usuário é obrigatória'}), 400
        
        try:
            user_lat = float(user_lat)
            user_lng = float(user_lng)
        except (ValueError, TypeError):
            return jsonify({'error': 'Coordenadas inválidas'}), 400

        # Security: only allow GPS-sourced coordinates for validation
        # Expect mobile clients to send provider='gps' or is_gps=true
        provider_flag = False
        if isinstance(provider, bool):
            provider_flag = provider
        elif isinstance(provider, (int, float)):
            provider_flag = bool(provider)
        elif isinstance(provider, str):
            provider_flag = provider.lower() in ['gps', 'location', 'gpsprovider', 'true', '1']

        if not provider_flag:
            # Reject requests that don't explicitly declare GPS source
            return jsonify({
                'success': False,
                'error': 'Localização sem fonte GPS não pode ser usada para validar ponto. Use o app móvel (GPS).'
            }), 400
        
        print(f"[REGISTRO LOCATION] Funcionário: {funcionario_nome} ({funcionario_id})")
        print(f"[REGISTRO LOCATION] Localização: {user_lat}, {user_lng}")
        
        # Buscar configurações da empresa
        config_response = tabela_configuracoes.get_item(
            Key={'company_id': company_id}
        )
        
        config = config_response.get('Item', {})
        
        # Verificar se a empresa tem localização configurada
        company_lat = config.get('company_lat')
        company_lng = config.get('company_lng')
        exigir_localizacao = config.get('exigir_localizacao', False)
        raio_permitido = config.get('raio_permitido', 100)
        
        # Converter Decimal para float se necessário
        if company_lat:
            company_lat = float(company_lat)
        if company_lng:
            company_lng = float(company_lng)
        if raio_permitido:
            raio_permitido = int(raio_permitido)
        
        print(f"[REGISTRO LOCATION] Config: company_lat={company_lat}, company_lng={company_lng}")
        print(f"[REGISTRO LOCATION] Config: exigir_localizacao={exigir_localizacao}, raio={raio_permitido}m")
        
        distance = None
        location_valid = True
        
        if exigir_localizacao:
            if not company_lat or not company_lng:
                return jsonify({
                    'success': False,
                    'error': 'Localização da empresa não configurada. Entre em contato com o RH.'
                }), 400
            
            # Validar localização
            location_valid, distance = validar_localizacao(
                user_lat, user_lng,
                company_lat, company_lng,
                raio_permitido
            )
            
            print(f"[REGISTRO LOCATION] Distância: {distance}m, Raio permitido: {raio_permitido}m")
            print(f"[REGISTRO LOCATION] Dentro do raio: {location_valid}")

            # Portaria 671/2021: o sistema NÃO pode impedir o registro de ponto.
            # Fora do raio nunca bloqueia — grava normalmente e sinaliza pro
            # painel administrativo avaliar (fora_do_raio/dentro_do_raio),
            # nunca exibido no app do funcionário.
        
        # Buscar dados do funcionário usando chave composta
        try:
            func_response = tabela_funcionarios.get_item(
                Key={
                    'company_id': company_id,
                    'id': funcionario_id
                }
            )
            funcionario = func_response.get('Item')
        except Exception as e:
            print(f"[REGISTRO LOCATION] Erro ao buscar funcionário: {e}")
            # Fallback: scan
            func_response = tabela_funcionarios.scan(
                FilterExpression=Attr('id').eq(funcionario_id) & Attr('company_id').eq(company_id)
            )
            items = func_response.get('Items', [])
            funcionario = items[0] if items else None
        
        if not funcionario:
            return jsonify({'error': 'Funcionário não encontrado'}), 404
        
        # Registrar ponto
        data_hora_atual = data.get('data_hora')
        if not data_hora_atual:
            data_hora_atual = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        
        hoje_str = data_hora_atual[:10]  # YYYY-MM-DD
        
        # Determinar tipo correto baseado nos registros do dia
        # Simples toggle: entrada → saída → entrada → saída ...
        try:
            response_registros_loc = tabela_registros.query(
                KeyConditionExpression=Key('company_id').eq(company_id) & Key('employee_id#date_time').begins_with(f"{funcionario_id}#{hoje_str}")
            )
            registros_dia_loc = sorted(response_registros_loc.get('Items', []), key=lambda x: x.get('employee_id#date_time', ''))
            # Filtrar registros INVALIDADOS/AJUSTADOS
            registros_dia_loc = [r for r in registros_dia_loc if (r.get('status') or 'ATIVO').upper() not in ('INVALIDADO', 'AJUSTADO')]
            
            if not registros_dia_loc:
                tipo = 'entrada'
            else:
                ultimo_tipo_loc = registros_dia_loc[-1].get('type', registros_dia_loc[-1].get('tipo', 'saida'))
                tipo = 'entrada' if ultimo_tipo_loc in ('saida', 'saída', 'saida_almoco', 'saida_antecipada') else 'saida'
        except Exception as e:
            print(f"[REGISTRO LOCATION] Erro ao determinar tipo: {e}")
            tipo = tipo_solicitado  # fallback para o tipo enviado pelo client

        # data_hora_calculo é sempre igual ao horário real da batida. O bônus de
        # tolerância para atrasos pequenos é aplicado apenas no cálculo de horas
        # trabalhadas (calculation_engine.calculate_tolerance_rounding_minutes),
        # nunca sobrescrevendo o horário exibido/gravado aqui.
        data_hora_calculo = data_hora_atual

        # Criar registro com schema correto da tabela TimeRecords
        # HASH: company_id, RANGE: employee_id#date_time
        # Optionally store accuracy and provider for auditing
        user_accuracy = data.get('accuracy') or data.get('accuracy_meters') or data.get('user_accuracy')
        registro_item = {
            'company_id': company_id,  # HASH key
            'employee_id#date_time': f"{funcionario_id}#{data_hora_atual}",  # RANGE key
            'data_hora': data_hora_atual,  # Horário REAL para exibição
            'data_hora_calculo': data_hora_calculo,  # Horário arredondado para cálculos
            'employee_id': funcionario_id,
            'type': tipo,  # Padronizado para 'type'
            'funcionario_nome': funcionario.get('nome', ''),
            'empresa_nome': funcionario.get('empresa_nome', ''),
            'method': 'LOCATION',  # Método de registro
            'user_lat': Decimal(str(user_lat)),
            'user_lng': Decimal(str(user_lng)),
            'distance_from_company': Decimal(str(distance)) if distance is not None else Decimal('0'),
            'dentro_do_raio': location_valid,
            'fora_do_raio': (not location_valid) if exigir_localizacao else None,
            'gps_status': 'ok' if exigir_localizacao else 'nao_exigido',
            'provider': 'gps',
        }

        # Save accuracy if provided
        if user_accuracy is not None:
            try:
                registro_item['user_accuracy'] = Decimal(str(user_accuracy))
            except Exception:
                registro_item['user_accuracy'] = user_accuracy
        
        # Salvar registro
        tabela_registros.put_item(Item=registro_item)
        
        print(f"[REGISTRO LOCATION] Ponto registrado com sucesso: {funcionario_id}#{data_hora_atual}")
        
        # Mapeamento de tipo para label amigável
        tipo_labels = {
            'entrada': 'Entrada',
            'saida': 'Saída',
            'saída': 'Saída',
        }
        tipo_label = tipo_labels.get(tipo, tipo)
        
        response_data = {
            'success': True,
            'message': f'Ponto de {tipo_label} registrado com sucesso!',
            'data_hora': data_hora_atual,
            'tipo': tipo,
            'tipo_label': tipo_label,
            'method': 'LOCATION',
            'location_valid': location_valid
        }
        
        if distance is not None:
            response_data['distance'] = formatar_distancia(distance)
            response_data['distance_meters'] = distance
        
        return jsonify(response_data), 200
        
    except Exception as e:
        print(f"[REGISTRO LOCATION] Erro: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@routes.route('/teste', methods=['GET', 'OPTIONS'])
def teste():
    return jsonify({'mensagem': 'Rota de teste funcionando!'}), 200