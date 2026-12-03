"""
Horas avulsas (horista) para funcionário com jornada fixa.

Caso de uso: a funcionária tem jornada fixa à tarde (ex.: 13:00–18:00) e, em
alguns dias, também trabalha de manhã como horista (ex.: 07:53–09:33). Essas
horas da manhã não devem entrar no banco de horas da jornada: são contadas à parte.

Regra: as batidas do dia são pareadas em ordem (entrada, saída). Um par que
termina até o início da jornada, ou começa a partir do fim dela, é um período
avulso. Os demais pares, e uma batida sem par, ficam na jornada normal e seguem
o cálculo de sempre (atraso, extra, banco).

Só vale para funcionário com `separar_horas_avulsas` ligado e com horário
previsto no dia.
"""

from typing import Dict, List, Optional, Tuple

from services.calculation_engine import _sorted_punches

CAMPO_FUNCIONARIO = 'separar_horas_avulsas'


def _hhmm_para_min(valor: Optional[str]) -> Optional[int]:
    if not valor or ':' not in str(valor):
        return None
    try:
        h, m = str(valor).strip()[:5].split(':')
        return int(h) * 60 + int(m)
    except ValueError:
        return None


def separa_horas_avulsas(funcionario: Dict) -> bool:
    valor = funcionario.get(CAMPO_FUNCIONARIO, False)
    if isinstance(valor, str):
        return valor.strip().lower() == 'true'
    return bool(valor)


def separar_horas_avulsas(
    records: List[Dict], inicio_jornada: Optional[str], fim_jornada: Optional[str],
) -> Tuple[List[Dict], List[Dict], int]:
    """
    Retorna (registros_da_jornada, periodos_avulsos, total_avulso_min).

    registros_da_jornada: os registros do dia sem as batidas dos períodos avulsos
    (declarações e demais registros não-batida continuam nele).
    periodos_avulsos: [{'inicio': 'HH:MM', 'fim': 'HH:MM', 'minutos': int}]
    """
    ini_j = _hhmm_para_min(inicio_jornada)
    fim_j = _hhmm_para_min(fim_jornada)
    if ini_j is None or fim_j is None or fim_j <= ini_j:
        return records, [], 0

    batidas = _sorted_punches(records)
    avulsos: List[Dict] = []
    ids_avulsos = set()
    for i in range(0, len(batidas) - 1, 2):
        (dt_ini, _, reg_ini), (dt_fim, _, reg_fim) = batidas[i], batidas[i + 1]
        ini_min = dt_ini.hour * 60 + dt_ini.minute
        fim_min = dt_fim.hour * 60 + dt_fim.minute
        if dt_fim.date() != dt_ini.date():
            continue  # par que vira a noite: deixa no cálculo normal
        if fim_min <= ini_j or ini_min >= fim_j:
            minutos = max(0, int((dt_fim - dt_ini).total_seconds() // 60))
            avulsos.append({
                'inicio': dt_ini.strftime('%H:%M'),
                'fim': dt_fim.strftime('%H:%M'),
                'minutos': minutos,
            })
            ids_avulsos.update((id(reg_ini), id(reg_fim)))

    if not avulsos:
        return records, [], 0
    registros_jornada = [r for r in records if id(r) not in ids_avulsos]
    return registros_jornada, avulsos, sum(a['minutos'] for a in avulsos)
