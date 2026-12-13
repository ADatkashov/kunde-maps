import 'dart:convert';

import 'package:flutter/services.dart';

import 'config.dart';
import 'models.dart';

const routeSourceId = 'kunde-route';
const primaryRouteLayerId = 'kunde-route-main';

Json routeFeatures(List<MapRoute> routes, MapRoute? selected) => {
  'type': 'FeatureCollection',
  'features': [
    for (final route in routes)
      {
        'type': 'Feature',
        'properties': {'selected': identical(route, selected)},
        'geometry': {
          'type': 'LineString',
          'coordinates': [
            for (final point in route.points) [point.lon, point.lat],
          ],
        },
      },
  ],
};

/// Builds the MapLibre style string for [config]: bundled KUNDE style, the
/// configured PMTiles archive and glyph origin, localised labels and the
/// route layers every KUNDE map shares.
Future<String> nativeStyle(
  MapsConfig config,
  bool dark,
  String language, {
  bool showPoi = true,
}) async {
  final path = dark
      ? 'packages/kunde_maps_sdk/assets/style-dark.json'
      : 'packages/kunde_maps_sdk/assets/style.json';
  final style = jsonDecode(await rootBundle.loadString(path)) as Json;
  final source = (style['sources'] as Json)['kunde'] as Json;
  final tile = secureTileUrl(config.tileUrl);
  // Hosted: pmtiles://https://host/file.pmtiles. Local file: pmtiles:///abs/path (triple slash).
  source['url'] = tile.scheme == 'file'
      ? 'pmtiles://${tile.path}'
      : 'pmtiles://$tile';
  style['glyphs'] =
      '${secureUrl(config.webUrl).origin}/fonts/{fontstack}/{range}.pbf';
  final layers = style['layers'] as List;
  if (!showPoi) {
    layers.removeWhere((layer) => (layer['id'] as String).startsWith('poi-'));
  }
  for (final layer in layers) {
    final templates = layer['metadata']?['kunde:text'] as Json?;
    if (templates != null && templates.containsKey(language)) {
      layer['layout']['text-field'] = templates[language];
    }
  }
  (style['sources'] as Json)[routeSourceId] = {
    'type': 'geojson',
    'data': routeFeatures(const [], null),
  };
  // Route colours follow the ZANGAR-aligned primary (see feat/design-zangar-alignment / ui.css tokens).
  for (final (id, selected, color, width) in [
    ('kunde-route-alternatives', false, dark ? '#A3ADBD' : '#737F92', 4),
    ('kunde-route-casing', true, dark ? '#10182B' : '#FFFFFF', 10),
    (primaryRouteLayerId, true, dark ? '#B8C4FF' : '#3730A3', 6),
  ]) {
    (style['layers'] as List).add({
      'id': id,
      'type': 'line',
      'source': routeSourceId,
      'filter': [
        '==',
        ['get', 'selected'],
        selected,
      ],
      'layout': {'line-cap': 'round', 'line-join': 'round'},
      'paint': {'line-color': color, 'line-width': width, 'line-opacity': 1},
    });
  }
  return jsonEncode(style);
}
