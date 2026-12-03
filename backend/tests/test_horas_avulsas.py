from services.horas_avulsas import separa_horas_avulsas, separar_horas_avulsas


def _b(hhmm, tipo='entrada', data='2026-11-04', **extra):
    return {'data_hora': f'{data} {hhmm}:00', 'type': tipo, 'status': 'ATIVO', **extra}


def test_manha_avulsa_e_tarde_na_jornada():
    regs = [_b('07:53'), _b('09:33', 'saida'), _b('13:00'), _b('18:01', 'saída')]
    jornada, avulsos, total = separar_horas_avulsas(regs, '13:00', '18:00')
    assert [r['data_hora'][11:16] for r in jornada] == ['13:00', '18:01']
    assert avulsos == [{'inicio': '07:53', 'fim': '09:33', 'minutos': 100}]
    assert total == 100


def test_so_jornada_nao_separa_nada():
    regs = [_b('13:01'), _b('18:05', 'saída')]
    jornada, avulsos, total = separar_horas_avulsas(regs, '13:00', '18:00')
    assert jornada == regs and avulsos == [] and total == 0


def test_esqueceu_batida_da_tarde_manha_continua_avulsa():
    # 07:53 / 09:33 / 18:01 — faltou a entrada das 13:00: a manhã sai à parte e a
    # tarde fica com 1 batida (dia incompleto), em vez de contar 10h seguidas.
    regs = [_b('07:53'), _b('09:33', 'saida'), _b('18:01', 'saída')]
    jornada, avulsos, total = separar_horas_avulsas(regs, '13:00', '18:00')
    assert [r['data_hora'][11:16] for r in jornada] == ['18:01']
    assert total == 100


def test_periodo_depois_da_jornada_tambem_e_avulso():
    regs = [_b('13:00'), _b('18:00', 'saida'), _b('19:00'), _b('21:30', 'saída')]
    _, avulsos, total = separar_horas_avulsas(regs, '13:00', '18:00')
    assert avulsos == [{'inicio': '19:00', 'fim': '21:30', 'minutos': 150}]
    assert total == 150


def test_periodo_que_entra_na_jornada_fica_na_jornada():
    regs = [_b('11:00'), _b('14:00', 'saida'), _b('15:00'), _b('18:00', 'saída')]
    jornada, avulsos, _ = separar_horas_avulsas(regs, '13:00', '18:00')
    assert avulsos == [] and jornada == regs


def test_declaracao_e_invalidados_nao_sao_pareados():
    regs = [
        _b('07:50'), _b('08:10', 'saida', status='INVALIDADO'), _b('09:30', 'saida'),
        {'data_hora': '2026-11-04 00:00:10', 'type': 'declaracao', 'status': 'ATIVO'},
        _b('13:00'), _b('18:00', 'saída'),
    ]
    jornada, avulsos, total = separar_horas_avulsas(regs, '13:00', '18:00')
    assert avulsos == [{'inicio': '07:50', 'fim': '09:30', 'minutos': 100}]
    assert any(r['type'] == 'declaracao' for r in jornada)
    assert total == 100


def test_sem_horario_no_dia_nao_separa():
    regs = [_b('07:53'), _b('09:33', 'saida')]
    assert separar_horas_avulsas(regs, None, None) == (regs, [], 0)


def test_flag_do_funcionario():
    assert separa_horas_avulsas({'separar_horas_avulsas': True})
    assert separa_horas_avulsas({'separar_horas_avulsas': 'true'})
    assert not separa_horas_avulsas({})
