/**
 * Atualização automática do painel (service worker do PWA).
 *
 * O navegador guarda uma cópia do painel. Sem isto, uma aba aberta por dias
 * continua na versão antiga. Aqui o painel:
 *  - procura versão nova a cada 30 min e sempre que a aba volta a ficar visível;
 *  - quando a versão nova assume, NÃO recarrega no meio do uso: avisa e recarrega
 *    quando a aba vai para segundo plano, na próxima troca de página
 *    (ver AtualizacaoDisponivel) ou quando o usuário clica em "Atualizar agora".
 */

const INTERVALO_VERIFICACAO_MS = 30 * 60 * 1000;

let atualizacaoPendente = false;
const ouvintes = new Set<() => void>();

export const haAtualizacaoPendente = (): boolean => atualizacaoPendente;

export function aoDetectarAtualizacao(fn: () => void): () => void {
  ouvintes.add(fn);
  return () => { ouvintes.delete(fn); };
}

export function aplicarAtualizacao(): void {
  window.location.reload();
}

export function registrarServiceWorker(): void {
  if (!('serviceWorker' in navigator) || import.meta.env.DEV) return;
  const sw = navigator.serviceWorker;

  // Na primeira instalação o SW também assume a página: isso não é versão nova.
  let controladorAtual = sw.controller;
  sw.addEventListener('controllerchange', () => {
    const tinhaControlador = !!controladorAtual;
    controladorAtual = sw.controller;
    if (!tinhaControlador || atualizacaoPendente) return;
    atualizacaoPendente = true;
    ouvintes.forEach(fn => fn());
    if (document.visibilityState === 'hidden') aplicarAtualizacao();
  });

  const registrar = () => {
    sw.register('/sw.js', { scope: '/' })
      .then(reg => {
        const verificar = () => {
          if (navigator.onLine) reg.update().catch(() => { /* sem rede: tenta depois */ });
        };
        window.setInterval(verificar, INTERVALO_VERIFICACAO_MS);
        document.addEventListener('visibilitychange', () => {
          if (document.visibilityState === 'hidden') {
            if (atualizacaoPendente) aplicarAtualizacao();
          } else {
            verificar();
          }
        });
      })
      .catch(err => console.warn('Falha ao registrar service worker', err));
  };

  if (document.readyState === 'complete') registrar();
  else window.addEventListener('load', registrar);
}
