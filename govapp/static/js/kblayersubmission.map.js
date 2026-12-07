var projection = ol.proj.get("EPSG:3857");
var projectionExtent = projection.getExtent();
var s = ol.extent.getWidth(this.projectionExtent) / 256;
var matrixSet = "mercator";
var resolutions = new Array(21);
var matrixIds = new Array(21);
for (var c = 0; c < 21; ++c)
    resolutions[c] = s / Math.pow(2, c),
    matrixIds[c] = matrixSet + ":" + c;
var m = new ol.tilegrid.WMTS({
    origin: ol.extent.getTopLeft(projectionExtent),
    resolutions: resolutions,
    matrixIds: matrixIds
});

var map = new ol.Map({
  target: 'map-container',
  layers: [
    new ol.layer.Tile({
      name: "street",
      canDelete: "no",
      visible: !0,
      source: new ol.source.WMTS({
          url: "https://kmi.dpaw.wa.gov.au/geoserver/gwc/service/wmts",
          format: "image/png",
          layer: "public:mapbox-streets",
          matrixSet: matrixSet,
          projection: projection,
          tileGrid: m
      })

        // url: "https://kmi.dpaw.wa.gov.au/geoserver/gwc/service/wmts",
        // format: "image/png",
        // layer: "public:mapbox-streets",
        // style: 'default',
        // projection: 'EPSG:3857',
    }),
  ],
  view: new ol.View({
    center: ol.proj.fromLonLat([120, -24.5]),
    zoom: 5.2,
  }),
});

// Styles: this submission blue, the current active submission orange
// Points: a larger solid dot with a white outline, so a single point is easy to find on the base map
function make_style(stroke_colour, fill_colour) {
  return new ol.style.Style({
    fill: new ol.style.Fill({ color: fill_colour }),
    stroke: new ol.style.Stroke({ color: stroke_colour, width: 2 }),
    image: new ol.style.Circle({
      radius: 7,
      fill: new ol.style.Fill({ color: stroke_colour }),
      stroke: new ol.style.Stroke({ color: '#FFFFFF', width: 2 })
    })
  });
}
var this_style = make_style('#0d6efd', 'rgba(13, 110, 253, 0.2)');
var active_style = make_style('#fd7e14', 'rgba(253, 126, 20, 0.2)');

// Loads a submission's preview, built on demand from its original file (EPSG:4326)
function load_preview(submission_id, on_success, on_error) {
  var xhr = new XMLHttpRequest();
  xhr.open('GET', '/api/catalogue/layers/submissions/' + submission_id + '/preview/');
  xhr.setRequestHeader("Content-Type", "application/json")
  xhr.onload = function() {
    if (xhr.status == 200) {
      var data = JSON.parse(xhr.responseText);
      delete data.crs;
      var features = new ol.format.GeoJSON().readFeatures(data, { featureProjection: 'EPSG:3857' });
      on_success(features, xhr);
    } else {
      var message = "fail to load";
      try {
        message = JSON.parse(xhr.responseText).error || message;
      } catch (e) {}
      on_error(message);
    }
  };
  xhr.onerror = function() {
    on_error("fail to load");
  };
  xhr.send();
}

function show_preview_notice(xhr) {
  if (xhr.getResponseHeader('X-Preview-Simplified') !== 'true') {
    return;
  }
  var shown = Number(xhr.getResponseHeader('X-Preview-Feature-Count'));
  var total = Number(xhr.getResponseHeader('X-Preview-Total-Count'));
  var notice = $('#map-preview-notice');
  var detail = shown < total
    ? 'showing ' + shown.toLocaleString() + ' of ' + total.toLocaleString() + ' features; shapes may be simplified'
    : 'shapes may be simplified';
  notice.text('Simplified preview (' + detail + '). ');
  if (accessible_to_download) {
    notice.append($('<a>', {
      href: '/api/catalogue/layers/submissions/' + layer_submission_id + '/file',
      text: 'Download the original file'
    }));
    notice.append(document.createTextNode(' for full detail.'));
  }
  notice.show();
}

function show_preview_info(xhr) {
  var total = xhr.getResponseHeader('X-Preview-Total-Count');
  $('#map-info-features').text(total === null ? '---' : Number(total).toLocaleString());
  $('#map-info-geometry').text(xhr.getResponseHeader('X-Preview-Geometry-Type') || '---');
  var crs = xhr.getResponseHeader('X-Preview-Crs') || '---';
  $('#map-info-crs').text(crs);
  if (xhr.getResponseHeader('X-Preview-Crs-Mismatch') === 'true') {
    $('#map-crs-warning').text(
      'This file declares ' + crs + ' but its coordinates look like longitude/latitude, ' +
      'so the map shows them without reprojection.'
    ).show();
  }
}

function fit_to_features(source) {
  var extent = source.getExtent();
  if (!ol.extent.isEmpty(extent)) {
    map.getView().fit(extent, { padding: [30, 30, 30, 30], maxZoom: 16 });
  }
}

var vectorSource = new ol.source.Vector({
  loader: function(extent, resolution, projection) {
    load_preview(layer_submission_id, function(features, xhr) {
      $('#map-loading').hide();
      vectorSource.addFeatures(features);
      show_preview_notice(xhr);
      show_preview_info(xhr);
      fit_to_features(vectorSource);
    }, function(message) {
      $('#map-info-features, #map-info-geometry, #map-info-crs').text('---');
      $('#map-loading').css("color", "red")
      $('#map-loading').css("border-color", "red")
      $('#map-loading').css("width", "auto")
      $('#map-loading').text(message);
    });
  },
});

var vectorLayer = new ol.layer.Vector({ source: vectorSource, style: this_style });
map.addLayer(vectorLayer);

// Attributes popup: click a shape to see its properties
var popup = new ol.Overlay({
  element: document.getElementById('map-popup'),
  positioning: 'bottom-center',
  offset: [0, -10],
  autoPan: { animation: { duration: 250 } },
});
map.addOverlay(popup);

function close_popup() {
  popup.setPosition(undefined);
}

$('#map-popup-close').on('click', close_popup);

function show_popup(feature, layer, coordinate) {
  var content = $('#map-popup-content').empty();
  if (activeLayer && activeLayer.getVisible()) {
    content.append($('<div>', {
      'class': 'fw-bold mb-1',
      text: layer === activeLayer
        ? 'Current active submission (LM' + active_layer_submission_id + ')'
        : 'This submission (LM' + layer_submission_id + ')'
    }));
  }
  var properties = feature.getProperties();
  var keys = Object.keys(properties).filter(function(key) {
    return key !== feature.getGeometryName();
  });
  if (keys.length === 0) {
    content.append($('<div>', { text: 'No attributes.' }));
  } else {
    var table = $('<table>', { 'class': 'table table-sm table-bordered mb-0' });
    keys.forEach(function(key) {
      var value = properties[key];
      table.append($('<tr>')
        .append($('<th>', { text: key }))
        .append($('<td>', { text: value === null || value === undefined ? '' : String(value) })));
    });
    content.append(table);
  }
  popup.setPosition(coordinate);
}

map.on('singleclick', function(evt) {
  var hit = null;
  map.forEachFeatureAtPixel(evt.pixel, function(feature, layer) {
    hit = { feature: feature, layer: layer };
    return true;
  }, {
    hitTolerance: 5,
    layerFilter: function(layer) {
      return layer === vectorLayer || layer === activeLayer;
    }
  });
  if (hit) {
    show_popup(hit.feature, hit.layer, evt.coordinate);
  } else {
    close_popup();
  }
});

// Compare: the entry's current active submission, loaded once on first check
var activeLayer = null;

$('#map-compare-active').on('change', function() {
  var checkbox = $(this);
  var status = $('#map-compare-status');
  close_popup();
  if (activeLayer) {
    activeLayer.setVisible(checkbox.prop('checked'));
    return;
  }
  if (!checkbox.prop('checked')) {
    return;
  }
  checkbox.prop('disabled', true);
  status.css('color', '').text('Loading...');
  load_preview(active_layer_submission_id, function(features) {
    var activeSource = new ol.source.Vector({ features: features });
    activeLayer = new ol.layer.Vector({ source: activeSource, style: active_style });
    map.getLayers().insertAt(1, activeLayer);  // under this submission, above the base map
    activeLayer.setVisible(checkbox.prop('checked'));
    checkbox.prop('disabled', false);
    status.text('');
  }, function(message) {
    checkbox.prop('checked', false).prop('disabled', false);
    status.css('color', 'red').text(message);
  });
});
