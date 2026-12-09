# AKLARA Pulso — catálogo de componentes

Escribís HTML con **solo** estos componentes (por su clase) y las etiquetas de referencia. Cada componente
dice con qué elementos se escribe y qué puede contener. El nivel superior del documento admite: `band`,
`panel`, `stack`, `split`, `grid`, `heading`, `kicker`, `rule`, `break` y las referencias.

## Etiquetas de referencia (el sistema las completa)

| Etiqueta | Qué ubica |
|---|---|
| `<k-text ref="…" as="…"/>` | un texto del informe (título, período, titular, resumen de sección…) con un estilo de texto |
| `<k-metric ref="…" variant="hero\|strip\|card"/>` | una métrica (`hero.highlight` o `metric:<clave>`) con su valor, comparación y tendencia |
| `<k-block ref="…"/>` | un bloque ya escrito de una sección, entero: tabla, gráfico de barras, cita, tarjetas, aviso, párrafo |
| `<k-section ref="section:…" layout="standard\|feature\|split"/>` | atajo: una sección completa (título, resumen y bloques) armada con el diseño estándar de este sistema |
| `<k-attention ref="attention:…"/>` | un punto de atención (`attention:0`…) o todos en orden (`attention:*`) |
| `<k-methodology ref="methodology"/>` | las notas de metodología |

Reglas:
- Cada referencia va **vacía** (`<k-text … />`): el sistema completa su contenido.
- Cada pieza del informe aparece **exactamente una vez**. Las marcadas como obligatorias en la lista del informe
  no se pueden omitir. Si usás `attention:*` no ubiques además puntos sueltos, y si usás `<k-section>` no
  ubiques aparte su título, resumen ni bloques.
- Los títulos fijos `attention.title` ("Puntos de atención"), `notes.title` y `methodology.title` son opcionales.
- Un bloque se ubica tal como lo escribió el analista: no se cambia su tipo ni su variante.
- La lista de referencias de cada informe viene con el informe, con una vista previa de cada pieza.

## Estilos de texto (`as` de `<k-text>`)

Cada texto del informe tiene una forma: una línea, párrafos, el período, una lista o píldoras. Cada estilo acepta
solo algunas formas.

| `as` | Uso | Acepta |
|---|---|---|
| `title` | título del informe, en la cabecera | línea |
| `subtitle` | subtítulo del informe | línea |
| `period` | período y comparación | período |
| `display` | titular grande y pesado de apertura | línea |
| `deck` | bajada bajo el titular de apertura | línea, párrafos |
| `h2` | título de sección | línea |
| `h3` | título menor dentro de una sección | línea |
| `lede` | resumen de sección destacado | línea, párrafos |
| `prose` | texto corrido | línea, párrafos |
| `bullets` | puntos clave de la apertura, numerados en círculos violetas (`hero.highlights`) | lista |
| `chips` | metadatos de la apertura como píldoras (`hero.metadata`) | píldoras |

El resumen de una sección sin datos se muestra siempre como aviso de "no disponible", con el estilo que elijas.

## Contenedores

### band — `k-band`
Franja de ancho completo. Elementos: `section`, `header`, `div`.
Modificadores: `k-band--dark` (apertura: fondo oscuro de marca, texto claro, tarjetas translúcidas),
`k-band--soft` (destacado violeta suave).
Contiene: `split`, `grid`, `stack`, `heading`, `kicker`, `label`, `rule`, `<k-text>`, `<k-metric>`, `<k-block>`.
La oscura es la apertura del informe: una sola, al principio, con todo el pulso del período.

```html
<section class="k-band k-band--dark">
  <div class="k-stack k-stack--tight">
    <k-text ref="title" as="title"/>
    <k-text ref="period" as="period"/>
  </div>
  <div class="k-split k-split--wide-left k-split--center">
    <div class="k-col">
      <k-text ref="hero.headline" as="display"/>
      <k-text ref="hero.deck" as="deck"/>
    </div>
    <div class="k-col"><k-metric ref="hero.highlight" variant="hero"/></div>
  </div>
  <div class="k-grid k-grid--3">
    <k-metric ref="metric:ventas" variant="strip"/>
    <k-metric ref="metric:margen" variant="strip"/>
    <k-metric ref="metric:resultado" variant="strip"/>
  </div>
  <k-text ref="hero.highlights" as="bullets"/>
</section>
```

### panel — `k-panel`
Tarjeta blanca para una sección de análisis. Elementos: `section`, `div`, `aside`.
Modificadores: `k-panel--numbered` (pastilla violeta 01, 02… en su `heading`), `k-panel--quiet` (fondo
alternativo, sin sombra), `k-panel--accent` (filete violeta arriba).
Contiene: `heading`, `kicker`, `label`, `split`, `grid`, `stack`, `rule`, `<k-text>`, `<k-metric>`, `<k-block>`,
`<k-attention>`, `<k-methodology>`.

```html
<section class="k-panel k-panel--numbered">
  <header class="k-heading"><k-text ref="section:ventas.title" as="h2"/></header>
  <k-text ref="section:ventas.summary" as="lede"/>
  <k-block ref="section:ventas.block:0"/>
</section>
```

### stack — `k-stack`
Flujo vertical sin marco. Elementos: `section`, `div`.
Modificadores: `k-stack--tight`, `k-stack--loose`.
Contiene: cualquier componente y cualquier referencia.
Usalo para la cabecera (título, subtítulo, período) o para agrupar bloques sin dibujar un panel.

```html
<div class="k-stack k-stack--tight">
  <k-text ref="title" as="title"/>
  <k-text ref="subtitle" as="subtitle"/>
  <k-text ref="period" as="period"/>
</div>
```

### grid — `k-grid`
Columnas iguales para piezas cortas y comparables. Elementos: `div`, `section`.
Dos columnas por defecto; modificadores `k-grid--3`, `k-grid--4`, `k-grid--stretch` (celdas de igual alto).
Contiene: `panel`, `stack`, `<k-metric>`, `<k-block>`, `<k-attention>`, `<k-text>`.
**No se parte entre páginas:** solo contenido corto. Su contenido es angosto: un gráfico dibujado adentro usa el
formato angosto.

```html
<div class="k-grid k-grid--4">
  <k-metric ref="metric:ventas" variant="strip"/>
  <k-metric ref="metric:margen" variant="strip"/>
  <k-metric ref="metric:unidades" variant="strip"/>
  <k-metric ref="metric:ticket" variant="strip"/>
</div>
```

### split — `k-split`
Dos columnas: principal y complementaria. Elementos: `div`, `section`.
Mitades iguales por defecto; modificadores `k-split--wide-left`, `k-split--wide-right` (~60/40) y
`k-split--center` (centra verticalmente).
Contiene: exactamente dos `col`.
**No se parte entre páginas:** solo contenido corto en cada columna. Con `k-split--flow`, al imprimir se apila (la
columna principal y después la complementaria) y la principal puede partirse entre páginas: usalo cuando una
columna lleva más de dos bloques o una tabla y un gráfico. `<k-section layout="feature">` y `"split"` ya lo usan.

### col — `k-col`
Columna de un `split`. Elementos: `div`, `aside`.
Modificador: `k-col--rail` (contenido complementario: panel violeta suave).
Su contenido es angosto: un gráfico dibujado adentro usa el formato angosto (no achica la letra).
Contiene: `heading`, `kicker`, `label`, `grid`, `stack`, `panel`, `rule`, `<k-text>`, `<k-metric>`, `<k-block>`,
`<k-attention>`, `<k-methodology>`.

```html
<div class="k-split k-split--wide-left">
  <div class="k-col"><k-block ref="section:ventas.block:0"/></div>
  <aside class="k-col k-col--rail"><k-block ref="section:ventas.secondary:0"/></aside>
</div>
```

### heading — `k-heading`
Encabezado de un bloque. Elementos: `header`, `div`.
Contiene: `kicker`, `label`, `<k-text>` (normalmente `as="h2"`). Dentro de un `k-panel--numbered` muestra la
pastilla con el número de sección; el kicker va a su lado y el título debajo.

```html
<header class="k-heading"><p class="k-kicker">Rentabilidad</p><k-text ref="section:margen.title" as="h2"/></header>
```

## Texto libre

### kicker — `k-kicker`
Rótulo corto en versalitas sobre un título. Elementos: `p`, `span`, `div`. Texto libre de hasta 80
caracteres, **sin dígitos**: "Lo que preocupa", "Comercial", "En foco".

### label — `k-label`
Etiqueta corta en línea, de tono apagado. Elementos: `span`, `p`. Mismas reglas que el kicker.

## Marcadores (siempre vacíos)

### rule — `k-rule`
Separador horizontal fino. Elemento: `div`. `<div class="k-rule"></div>`

### break — `k-break`
Salto de página en el PDF; no se ve en pantalla. Elemento: `div`. `<div class="k-break"></div>`

## Lo que dibuja el sistema

Las métricas, tarjetas, gráficos, tablas, citas, avisos, puntos de atención y notas los dibuja el sistema con los
datos verificados del informe cuando ubicás su referencia. Vos elegís dónde van; no escribís su contenido ni sus
clases.

- `<k-metric>`: `hero` es la cifra destacada en un recuadro grande; `strip` y `card` son tarjetas con su
  comparación y un chip de tendencia (verde, rojo o neutro).
- Gráficos `bars` / `ranking`: filas con una barra dibujada; `distribution`: una barra de participación apilada
  con su leyenda.
- Gráficos `columns` (columnas en el tiempo), `line` (línea de un ratio) y `waterfall` (cascada: totales y
  sumas/restas entre ellos, con leyenda): dibujos. A ancho completo o en la columna principal se ven grandes; en
  una `col` o una `grid`, en formato angosto. En el celular se desplazan de costado dentro de su tarjeta.
- Tablas: encabezado violeta, cifras alineadas a la derecha. Una tabla muy ancha para A4 se desplaza de costado
  en pantalla y en el PDF sale partida en varias tablas, una debajo de otra, que repiten la primera columna
  (`pz-table-wrap--screen` y `pz-table-print`; lo decide el sistema).

## Límites dentro de columnas

Adentro de `grid`, `split` y `col` (que no se parten entre páginas) un bloque puede tener como máximo 8 filas
de tabla, 8 barras o 8 ítems de lista, y una tabla como máximo 4 columnas (una columna es más angosta que la
página). Lo más largo o más ancho va a ancho completo: directamente en un `panel`, un `stack`
o en el nivel superior.
