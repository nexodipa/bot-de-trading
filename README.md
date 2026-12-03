# ArcaFid | Laboratorio de simulación cuantitativa

Prototipo web de portafolio para explorar cómo se presentan el rendimiento, el riesgo y las decisiones de una estrategia cuantitativa. Está pensado para mostrar la interfaz y el flujo de simulación, no para captar fondos, gestionar capital ni recomendar inversiones.

**Qué mirar primero:** compara la curva de rendimiento con su referencia, revisa la caída desde máximos y cambia los supuestos del simulador para ver cómo cambia la proyección. Una proyección no es una rentabilidad observada ni una garantía.

## Qué puedes explorar

- Un panel de cartera con visualizaciones de rendimiento y drawdown.
- Simuladores de retorno y libro de órdenes.
- Un panel operativo que ilustra señales, ajustes de pesos y un historial de eventos.
- Vistas de portafolio y exportación de informes de ejemplo.

El punto de partida usa estados y posiciones de ejemplo. Las pantallas de brokers, órdenes, depósitos y límites de riesgo forman parte del prototipo; no demuestran ejecución en vivo, custodia ni controles operativos validados. No uses fondos, direcciones de pago ni credenciales reales.

## Ejecutar la interfaz en local

Con Node.js y npm instalados, desde la carpeta del proyecto:

```bash
npm install
npm run dev
```

Abre http://localhost:3000. Para compilar, ejecuta `npm run build`. La interfaz usa React, TypeScript, Vite y Tailwind CSS.

## Por dónde entrar al código

- [`src/App.tsx`](src/App.tsx): organiza las vistas y el estado de la interfaz.
- [`src/services/quantEngine.ts`](src/services/quantEngine.ts): estados y señales iniciales de ejemplo usados por la interfaz.
- [`package.json`](package.json): dependencias y comandos disponibles.

## English overview

A React and TypeScript portfolio prototype for exploring quantitative dashboards, drawdown and scenario assumptions with example data. It does not advertise investment services or verify live execution or investment performance. Start with the equity and drawdown views, then change the assumptions in the return simulator.
