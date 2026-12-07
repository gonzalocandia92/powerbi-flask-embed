# Fuentes embebidas en los informes

`report_fonts.py` lee los archivos de esta carpeta y los incluye en el HTML del informe como `@font-face` en base64. El PDF usa los mismos archivos, así que no hace falta instalarlos en la imagen Docker.

| Archivo | Familia | Peso | Uso |
|---|---|---|---|
| `Fraunces-Medium.ttf` | Fraunces | 500 | titular de portada (`font_display` de `aklara-pulso`) |
| `Fraunces-SemiBold.ttf` | Fraunces | 600 | títulos de sección, cifras grandes y citas |

## Origen y licencia

- **Copyright:** 2020 The Fraunces Project Authors (https://github.com/undercasetype/Fraunces).
- **Licencia:** SIL Open Font License 1.1 (https://openfontlicense.org), sin "Reserved Font Name".
- **Archivos:** instancias estáticas de Google Fonts, recortadas con fontTools al rango latino. Ese rango cubre ASCII y Latin-1 (incluye á é í ó ú ñ ü ¿ ¡ « »), la puntuación tipográfica, € y flechas.
- **Licencia en los archivos:** el recorte conserva la tabla `name` completa: copyright y URL de la licencia.
- **Texto completo de la licencia:** está en `OFL.txt`, copiado de `google/fonts` (`ofl/fraunces/OFL.txt`). Tiene que
  acompañar a los `.ttf`.

## Agregar o cambiar una familia

1. Copiar los `.ttf` recortados a esta carpeta.
2. Registrarlos en `EMBEDDED_FAMILIES` (`report_fonts.py`).
3. Nombrar la familia en el `font_display` o `font_body` del tema.

Cada familia suma unos 48 KB por peso al HTML.
