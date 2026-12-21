// El día de recojo de un retiro se cuenta en hora de Perú (UTC−5), como lo valida el servidor.   npm test
import { describe, expect, it } from 'vitest';
import { cuandoCorto, cuandoEs, diaEnPeru, diasHasta, diasParaRecoger, fichaDeDia } from './diaDeRecojo';

// Lunes 21/12/2026 a las 22:00 en Perú = martes 22/12 a las 03:00 UTC: para el servidor todavía es el 21.
const NOCHE_DEL_21 = Date.UTC(2026, 11, 22, 3, 0);
// Lunes 21/12/2026 a las 00:30 en Perú = 05:30 UTC.
const MADRUGADA_DEL_21 = Date.UTC(2026, 11, 21, 5, 30);

describe('diaEnPeru', () => {
  it('cuenta el día en Perú aunque en UTC ya sea el siguiente', () => {
    expect(diaEnPeru(0, NOCHE_DEL_21)).toBe('2026-12-21');
    expect(diaEnPeru(1, NOCHE_DEL_21)).toBe('2026-12-22');
    expect(diaEnPeru(0, MADRUGADA_DEL_21)).toBe('2026-12-21');
  });

  it('ofrece de hoy al séptimo día (8 fichas), cruzando el fin de año', () => {
    const dias = diasParaRecoger(Date.UTC(2026, 11, 28, 15, 0));
    expect(dias).toHaveLength(8);
    expect(dias[0]).toBe('2026-12-28');
    expect(dias[7]).toBe('2027-01-04');
  });
});

describe('cómo se nombra el día', () => {
  it('dice hoy, mañana o el día con su nombre', () => {
    expect(diasHasta('2026-12-21', NOCHE_DEL_21)).toBe(0);
    expect(diasHasta('2026-12-20', NOCHE_DEL_21)).toBe(-1);
    expect(cuandoEs('2026-12-21', NOCHE_DEL_21)).toBe('hoy');
    expect(cuandoEs('2026-12-22', NOCHE_DEL_21)).toBe('mañana');
    expect(cuandoEs('2026-12-23', NOCHE_DEL_21)).toBe('el miércoles 23 de diciembre');
    expect(cuandoCorto('2026-12-23', NOCHE_DEL_21)).toBe('el mié 23 dic');
  });

  it('arma la ficha del selector sin correr el día por la zona horaria', () => {
    expect(fichaDeDia('2026-12-21', NOCHE_DEL_21)).toEqual({ arriba: 'Hoy', numero: '21', mes: 'dic', nombre: 'hoy, lunes 21 de diciembre' });
    expect(fichaDeDia('2026-12-22', NOCHE_DEL_21).arriba).toBe('Mañana');
    expect(fichaDeDia('2026-12-24', NOCHE_DEL_21)).toMatchObject({ arriba: 'jue', numero: '24', nombre: 'jueves 24 de diciembre' });
  });
});
