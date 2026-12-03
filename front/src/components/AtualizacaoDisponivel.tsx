import React, { useEffect, useRef, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { Box, Button, Typography } from '@mui/material';
import { aoDetectarAtualizacao, aplicarAtualizacao, haAtualizacaoPendente } from '../utils/swUpdate';

/**
 * Aviso de versão nova do painel. Recarrega sozinho na próxima troca de página
 * (momento seguro, fora de formulários) ou quando o usuário clica em "Atualizar agora".
 */
const AtualizacaoDisponivel: React.FC = () => {
  const [pendente, setPendente] = useState(haAtualizacaoPendente());
  const { pathname } = useLocation();
  const primeiraRota = useRef(pathname);

  useEffect(() => aoDetectarAtualizacao(() => setPendente(true)), []);

  useEffect(() => {
    if (pendente && pathname !== primeiraRota.current) aplicarAtualizacao();
    primeiraRota.current = pathname;
  }, [pathname, pendente]);

  if (!pendente) return null;

  return (
    <Box
      role="status"
      sx={{
        position: 'fixed', left: 16, bottom: 16, zIndex: 2000,
        display: 'flex', alignItems: 'center', gap: 1.5, px: 2, py: 1.2,
        borderRadius: 2, background: 'rgba(15,23,42,0.96)', border: '1px solid rgba(59,130,246,0.5)',
        boxShadow: '0 12px 32px rgba(0,0,0,0.4)',
      }}
    >
      <Typography sx={{ color: 'white', fontSize: 13 }}>Nova versão do sistema disponível</Typography>
      <Button size="small" variant="contained" onClick={aplicarAtualizacao} sx={{ fontWeight: 700 }}>
        Atualizar agora
      </Button>
    </Box>
  );
};

export default AtualizacaoDisponivel;
