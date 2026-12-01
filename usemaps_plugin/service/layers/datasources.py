import time
import os
import tempfile
from datetime import datetime
import json
import re

from typing import List, Iterable, Any, Dict, Optional
from qgis.core import (QgsCoordinateTransform, QgsCoordinateReferenceSystem, QgsEditFormConfig, QgsEditorWidgetSetup,
                       QgsAttributeEditorContainer, QgsAttributeEditorField, QgsMapLayer, NULL, QgsFieldConstraints,
                       QgsProject, QgsVectorLayer, QgsTask, QgsApplication, QgsFeature, Qgis, QgsFeatureRequest,
                       QgsSingleSymbolRenderer, QgsMarkerSymbol, QgsLineSymbol, QgsFillSymbol, QgsPalLayerSettings,
                       QgsVectorLayerSimpleLabeling, QgsTextFormat, QgsWkbTypes, QgsCategorizedSymbolRenderer,
                       QgsRendererCategory,QgsSymbol, QgsUnitTypes, QgsRuleBasedRenderer, QgsField, QgsFields, QgsDefaultValue, QgsAttributeTableConfig)
from qgis.utils import iface
from qgis.PyQt.QtXml import QDomDocument
from qgis.PyQt.QtCore import QObject, pyqtSignal, QDate, QDateTime, QTime, QVariant
from qgis.PyQt.QtGui import QColor

from . import DATA_SOURCE_REGISTRY, RELATION_VALUES_MAPPING_REGISTRY

from ...tools.logger import Logger
from ...tools.connection import CONNECTION
from ...tools.project_variables import save_layer_mapping

RASTER_ZOOM_LEVEL = {
    0: 591657527.591555, 1: 295828763.795777, 2: 147914381.897889, 3: 73957190.948944,
    4: 36978595.474472, 5: 18489297.737236, 6: 9244648.868618, 7: 4622324.434309,
    8: 2311162.217155, 9: 1155581.108577, 10: 577790.554289, 11: 288895.277144,
    12: 144447.638572, 13: 72223.819286, 14: 36111.909643, 15: 18055.954822,
    16: 9027.977411, 17: 4513.988705, 18: 2256.994353, 19: 1128.497176,
    20: 564.248588, 21: 282.124294, 22: 141.062147, 23: 70.5310735
}

class Datasource(QObject, Logger):
    """ Klasa bazowa dla źródeł danych systemowych """

    def __init__(self, data: dict, parent=None):
        super(Datasource, self).__init__(parent)
        self.name = data['name']
        self.display_name = data['verbose_name']
        self.attributes_schema = data['attributes_schema']
        self.geom_column_name = self.attributes_schema.get('geometry_name')
        self.id_column_name = self.attributes_schema['id_name']


class FeatureLayer(QObject, Logger):
    """ Bazowa klasa dla warstw wektorowych """

    on_features = pyqtSignal(object)  # bytes
    on_reload = pyqtSignal(bool)
    features_loaded = pyqtSignal(object)
    loading_changed = pyqtSignal(bool)

    def __init__(self, data: dict, parent=None):
        super(FeatureLayer, self).__init__(parent)

        # Lista warstw dla danego typu
        self.parent = parent
        self.layers = []
        self.first = False

        self.datasource = None
        self.id = data['id']
        self.datasource_name = data['datasource_name']
        self.name = data['name']
        self.srid = data['srid']
        self.topo_layer = data['layer_scope'] in (
            'water', 'sewer') and not 'watermeters' in self.datasource_name
        self.geometry_type = 'multipoint' if self.name == 'water_watermeters' else data[
            'geometry_type']
        self.style = data['style_qgis']
        self.default_values = {}
        self.layer_scope = data.get('layer_scope')
        self.form_schema = data['form_schema']
        self.write_permission = data['write_permission']
        self.valid_fields = []
        self.filter_expression = data.get("filter_expression")

        self._clear_dependencies = {}
        self.is_loading = False

        self.connectSignals()

    def _get_datasource(self, datasource_name: str) -> Datasource:
        """ Pobranie źródła danych """
        datasource = DATA_SOURCE_REGISTRY.get(datasource_name)
        if datasource is None:
            datasource_meta = CONNECTION.get(
                f'/api/v2/datasources/{datasource_name}', sync=True)
            if not datasource_meta.get('data'):
                return
            datasource = Datasource(datasource_meta['data'])
            DATA_SOURCE_REGISTRY[datasource_name] = datasource
        return datasource

    def setLayer(self, layer=None, from_project=False):
        """ Rejestracja warstwy QGIS """
        if layer and not QgsProject.instance().layerTreeRoot().findLayers():
            self.first = True
        else:
            self.first = False
        if isinstance(self.sender(), QgsMapLayer):
            # Usunięcie warstwy z TOC
            try:
                self.layers.remove(self.sender())
            except ValueError:
                # Dla pierwszej wczytanej warstwy zwraca błąd,
                # który trzeba obsłużyć indywidualnie
                del self.layers[0]
            self.log(self.layers)
            self.unregisterLayer(self.sender())
        if not layer:
            return
        if self.datasource is None:
            self.datasource = self._get_datasource(self.datasource_name)
        # Ustawienia warstwy
        layer.setCustomProperty("skipMemoryLayersCheck", 1)
        save_layer_mapping(layer_qgis_id=layer.id(), layer_gisbox_id=self.id)
        # Zarejestrowanie warstwy
        self.layers.append(layer)
        self.registerLayer(layer)
        if from_project:
            self._reload_layer_metadata()
        self.setLayerAttributeForm(layer, self.form_schema)
        if layer is not None and len(self.layers) == 1:
            # Pobieranie obiektów warstwy (tylko za pierwszym razem)
            self.getFeatures()

    def _validate_fields(self, form_schema: dict):
        elements = form_schema.get('elements')
        return [inner_element['attribute'] for element in elements for inner_element in element['elements']]

    def registerLayer(self, layer):
        """ Zarejestrowanie warstwy """
        # Odznaczenie pozycji w menu w przypadku usunięcia warstwy z QGIS
        layer.willBeDeleted.connect(self.setLayer)
        layer.beforeCommitChanges.connect(self.manageFeatures)
        self.checkLayer(True)
        # Usunięcie z legendy ikony warstwy tymczasowej
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        indicators = iface.layerTreeView().indicators(node)
        if indicators:
            iface.layerTreeView().removeIndicator(node, indicators[0])

    def unregisterLayer(self, layer):
        """ Wyrejestrowanie warstwy """
        if not self.layers:
            self.checkLayer(False)
            pass
        try:
            layer.willBeDeleted.disconnect(self.setLayer)
        except Exception as e:
            self.log(e)

    def checkLayer(self, state):
        try:
            self.parent.setChecked(state)
        except Exception as e:
            self.log(e)

    def zoomToExtent(self, layer):
        """ Przybiżenie do warstwy z innym układem współrzędnych """
        # Przybliżamy tylko do pierwszej dodanej warstwy
        if not self.first:
            return
        if layer.crs().authid() != QgsProject.instance().crs().authid():
            extent = layer.extent()
            fromCrs = QgsCoordinateReferenceSystem(layer.crs().authid())
            toCrs = QgsCoordinateReferenceSystem(
                QgsProject.instance().crs().authid())
            transformation = QgsCoordinateTransform(
                fromCrs, toCrs, QgsProject.instance())
            extent = transformation.transform(extent)
        else:
            extent = layer.extent()
        iface.mapCanvas().setExtent(extent.scaled(1.1))
        layer.triggerRepaint()
        self.first = False

    def connectSignals(self):
        """ Podłączanie sygnałów """
        self.on_features.connect(self.onFeatures)
        self.on_reload.connect(self.onReload)
        self.features_loaded.connect(self._on_features_loaded)

    def _set_loading(self, state: bool) -> None:
        """ Zmiana stanu wczytywania danych warstwy """
        if self.is_loading == state:
            return
        self.is_loading = state
        self.loading_changed.emit(state)

    def _on_download_error(self, response: dict = None) -> None:
        """ Blad pobierania danych warstwy, zwolnienie blokady interfejsu """
        self._set_loading(False)

    def _on_features_loaded(self, layer: QgsVectorLayer) -> None:
        """Wyświetla komunikat po zakończeniu wczytywania obiektów warstwy"""
        for layer_instance in self.layers:
            self.setLayerAttributeForm(layer_instance, self.form_schema)
        self.message(
            self.tr('Wczytano warstwę: {}').format(layer.name()),
            level=Qgis.MessageLevel.Success,
            duration=5,
        )

    def _reload_layer_metadata(self):
        self.datasource = self._get_datasource(self.datasource_name)
        self.fields = {
            attr['name']: attr
            for attr in self.datasource.attributes_schema['attributes']
        }
        if self.id:
            self.metadata = CONNECTION.get(f'/api/v2/features-layers/{self.id}', True)
            if self.metadata and 'data' in self.metadata:
                self.form_schema = self.metadata['data']['form_schema']
                self.filter_expression = self.metadata['data'].get('filter_expression')
                self.valid_fields = self._validate_fields(
                    form_schema=self.form_schema)
            else:
                self.log(f"Nie można było pobrać metadanych dla warstwy {self.id}: {self.metadata}")

    def loadLayer(self, checked=False, group=None, toc_name=None, overridden_style_web=None):
        """ Wczytywanie warstwy do QGIS """

        if not toc_name:
            toc_name = self.name
        if self.layers:
            layer = self.layers[0].clone()
            layer.updateExtents(True)
        else:
            self._reload_layer_metadata()
            fields_table = []
            for field_name in self.valid_fields:
                field = self.fields.get(field_name)
                if field is None:
                    continue
                if field_name == self.datasource.geom_column_name:
                    continue
                data_type = field.get('data_type')
                if data_type.get('name', 'string') in ('decimal', 'float'):
                    fields_table.append('%s:real(20,%s)' % (
                        field_name, field.get('decimal_places', 3)))
                elif data_type.get('name') in ('text', 'hyperlink'):
                    fields_table.append('%s:%s(%s)' %
                                        (field_name, 'string',
                                        data_type.get("max_length", '-1') or '-1'))
                elif data_type.get('name', 'string') == 'integer':
                    fields_table.append('%s:int8' % field['name'])
                else:
                    fields_table.append('%s:%s' %
                                        (field_name, data_type['name']))
            qgis_fields = 'field=%s' % '&field='.join(
                fields_table)
            layer = QgsVectorLayer('%s?crs=epsg:%s&%s' % (
                self.geometry_type, self.srid, qgis_fields), toc_name, 'memory')
            self.message(self.tr('Wczytywanie warstwy: {}...').format(toc_name), duration=5)
            # Warstwa tylko do odczytu
            if self.topo_layer or self.layer_scope == 'module' or not self.write_permission:
                layer.setReadOnly(True)
        # Nadanie stylu - musi być przed set layer, ze wzgledu na to,
        # że nadanie stylu nadpisuje `customProperties` warstwy
        self.setStyle(layer, overridden_style_web=overridden_style_web)
        self.setLayer(layer)
        if group is None:
            QgsProject.instance().addMapLayer(layer)
            node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        else:
            QgsProject.instance().addMapLayer(layer, False)
            node = group.addLayer(layer)

        layer.setName(toc_name)
        layer.reload()
        layer.triggerRepaint()

        self.deleteTemporaryIcons(layer)
        return node

    def deleteTemporaryIcons(self, layer):
        node = QgsProject.instance().layerTreeRoot().findLayer(layer.id())
        indicators = iface.layerTreeView().indicators(node)
        if indicators:
            iface.layerTreeView().removeIndicator(node, indicators[0])

    def setStyle(self, layer: QgsVectorLayer, overridden_style_web: dict = None) -> None:
        """ Wczytanie stylu warstwy jeśli istnieje """
        if overridden_style_web:
            self.apply_usemaps_style(layer, overridden_style_web=overridden_style_web)
        elif self.style:
            document = QDomDocument()
            document.setContent(self.style)
            layer.importNamedStyle(document)
        else:
            self.apply_usemaps_style(layer)

    def _create_qgis_symbol(self, style_dict: dict, geom_type: int) -> QgsSymbol:
        """ Odwzorowanie stylu 'style_web' z Usemaps na silnik QGIS """

        color = QColor(next((style_dict.get(k) for k in ('fill-color', 'line-color', 'circle-color') \
                             if style_dict.get(k)), '#3388ff'))

        if geom_type == QgsWkbTypes.PolygonGeometry:
            dash_array = style_dict.get('line-dash', [])
            outline_color = QColor(style_dict.get('fill-outline-color', '#000000'))
            outline_color.setAlphaF(float(style_dict.get('fill-outline-opacity', 1.0)))

            symbol = QgsFillSymbol.createSimple({
                'color': color.name(),
                'outline_color': outline_color.name(),
                'outline_width': str(style_dict.get('line-width', 0.2) * 0.75),
                'outline_style': next(
                    (style for condition, style in (
                        (not dash_array, 'solid'),
                        (dash_array == [1, 5], 'dot'),
                        (dash_array == [10, 40], 'dash'),
                        (dash_array == [10, 10], 'dash'),
                        (dash_array == [10, 1, 10], 'dash dot')
                    ) if condition),
                    'solid'
                )
            })
            symbol.setOpacity(style_dict.get('fill-opacity', style_dict.get('opacity', 1.0)))

            symbol_layer = symbol.symbolLayer(0)
            if symbol_layer:
                symbol_layer.setStrokeWidthUnit(QgsUnitTypes.RenderPoints)
                symbol_layer.setStrokeColor(outline_color)

        elif geom_type == QgsWkbTypes.LineGeometry:
            symbol = QgsLineSymbol.createSimple({
                'line_color': color.name(),
                'line_width': str(style_dict.get('line-width', 1.0) * 0.75),
                'line_style': 'solid' if not style_dict.get('line-dash') else 'dash'
            })
            if style_dict.get('line-dash'):
                symbol.symbolLayer(0).setCustomDashVector(style_dict['line-dash'])
                symbol.symbolLayer(0).setUseCustomDashPattern(True)

            symbol.setWidthUnit(QgsUnitTypes.RenderPoints)

            opacity = style_dict.get('line-opacity')
            if opacity is None:
                opacity = style_dict.get('opacity')
            if opacity is None:
                opacity = style_dict.get('fill-opacity')

            symbol.setOpacity(float(opacity) if opacity is not None else 1.0)

        elif geom_type == QgsWkbTypes.PointGeometry:
            outline_width = style_dict.get('circle-outline-width', 0)
            outline_color = QColor(style_dict.get('circle-outline-color', '#000000'))
            outline_color.setAlphaF(float(style_dict.get('circle-outline-opacity', 1.0)))

            symbol = QgsMarkerSymbol.createSimple({
                'color': color.name(),
                'size': str(style_dict.get('circle-radius', 3.0) * 1.5),
                'outline_color': outline_color.name(),
                'outline_width': str(outline_width * 0.75),
                'outline_style': 'solid' if outline_width else 'no'
            })
            symbol.setSizeUnit(QgsUnitTypes.RenderPoints)
            symbol.setOpacity(style_dict.get('fill-opacity', style_dict.get('opacity', 1.0)))

            symbol_layer = symbol.symbolLayer(0)
            if symbol_layer:
                symbol_layer.setStrokeWidthUnit(QgsUnitTypes.RenderPoints)
                symbol_layer.setStrokeColor(outline_color)

        else:
            return QgsSymbol.defaultSymbol(geom_type)

        return symbol

    def apply_usemaps_style(self, layer: QgsVectorLayer, overridden_style_web: dict = None) -> None:
        """ Aplikuje styl i poprawnie ustawia poziomy skalowe """
        data = self.metadata.get('data', {})
        style_web = overridden_style_web if overridden_style_web else data.get('style_web', {})
        if not style_web:
            return

        # Poziomy skalowe
        if any(style_web.get(k) is not None for k in ('minzoom', 'maxzoom')):
            layer.setScaleBasedVisibility(True)
            layer.setMinimumScale(RASTER_ZOOM_LEVEL.get(style_web.get('minzoom'), 0))
            layer.setMaximumScale(RASTER_ZOOM_LEVEL.get(style_web.get('maxzoom'), 0))

        geom_type = layer.geometryType()

        # Symbol domyślny
        default_symbol = self._create_qgis_symbol(style_web, geom_type)

        ranges_config = style_web.get('ranges', {})
        uniques_config = style_web.get('uniques', {})

        # Obsługa stopniowej
        if ranges_config.get('values'):
            root_rule = QgsRuleBasedRenderer.Rule(None)
            prop = ranges_config.get('property')

            # Ustalanie prawdziwej nazwy pola
            field_name = prop
            if prop.startswith('mvt_int_') and layer.fields().indexFromName(prop) == -1:
                clean_prop = prop.replace('mvt_int_', '')
                if layer.fields().indexFromName(clean_prop) != -1:
                    field_name = clean_prop

            # Sprawdzenie typu pola w QGIS
            field_idx = layer.fields().indexFromName(field_name)
            field_type = None
            if field_idx != -1:
                field_type = layer.fields().field(field_idx).type()

            for r in ranges_config['values']:
                symbol = self._create_qgis_symbol(r, geom_type)
                label = r.get('label', '')
                min_val_raw = r["min-value"]
                max_val_raw = r["max-value"]

                expression = ""

                # Pole typu TIME
                if field_type == QVariant.Time:
                    t_min = datetime.fromtimestamp(min_val_raw)
                    t_max = datetime.fromtimestamp(max_val_raw)
                    min_str = f"make_time({t_min.hour}, {t_min.minute}, {t_min.second})"
                    max_str = f"make_time({t_max.hour}, {t_max.minute}, {t_max.second})"
                    expression = f'"{field_name}" >= {min_str} AND "{field_name}" <= {max_str}'

                # Pole typu DATE
                elif field_type == QVariant.Date:
                    d_min = datetime.fromtimestamp(min_val_raw)
                    d_max = datetime.fromtimestamp(max_val_raw)
                    min_str = f"to_date('{d_min.strftime('%Y-%m-%d')}')"
                    max_str = f"to_date('{d_max.strftime('%Y-%m-%d')}')"
                    expression = f'"{field_name}" >= {min_str} AND "{field_name}" <= {max_str}'

                # Pole typu DATETIME
                elif field_type == QVariant.DateTime:
                    dt_min = datetime.fromtimestamp(min_val_raw)
                    dt_max = datetime.fromtimestamp(max_val_raw)
                    min_str = f"to_datetime('{dt_min.strftime('%Y-%m-%d %H:%M:%S')}')"
                    max_str = f"to_datetime('{dt_max.strftime('%Y-%m-%d %H:%M:%S')}')"
                    expression = f'"{field_name}" >= {min_str} AND "{field_name}" <= {max_str}'

                # Zwykłe liczby (Int/Double)
                else:
                    expression = f'"{field_name}" >= {min_val_raw} AND "{field_name}" <= {max_val_raw}'

                rule = QgsRuleBasedRenderer.Rule(symbol)
                rule.setFilterExpression(expression)
                rule.setLabel(str(label))
                root_rule.appendChild(rule)

            # Pozostałe które nie weszły do reguły
            else_rule = QgsRuleBasedRenderer.Rule(default_symbol.clone())
            else_rule.setIsElse(True)
            else_rule.setLabel(self.tr("Pozostałe"))
            root_rule.appendChild(else_rule)

            layer.setRenderer(QgsRuleBasedRenderer(root_rule))

        # Obsługa unikalnej
        elif uniques_config.get('values'):
            prop = uniques_config.get('property')
            categories_list = []

            # Typ pola
            field_idx = layer.fields().indexFromName(prop)
            field_type = None
            if field_idx != -1:
                field_type = layer.fields().field(field_idx).type()

            for k, v in uniques_config['values'].items():
                symbol = self._create_qgis_symbol(v, geom_type)
                val = v.get('value', k)
                label = str(v.get('label', str(val)))

                converted_val = val

                # Konwersja String -> Typ QGIS dla unikalnych wartości
                if isinstance(val, str):
                    # Czas
                    if field_type == QVariant.Time:
                        t = QTime.fromString(val, "HH:mm:ss")
                        if not t.isValid():
                            t = QTime.fromString(val, "HH:mm")
                        if t.isValid():
                            converted_val = t

                    # Data
                    elif field_type == QVariant.Date:
                        d = QDate.fromString(val, "yyyy-MM-dd")
                        if not d.isValid():
                            d = QDate.fromString(val, "dd-MM-yyyy")
                        if d.isValid():
                            converted_val = d

                    # Data i Czas
                    elif field_type == QVariant.DateTime:
                        dt = QDateTime.fromString(val, "dd-MM-yyyy HH:mm")
                        if not dt.isValid():
                            dt = QDateTime.fromString(val, "yyyy-MM-dd HH:mm:ss")
                        if not dt.isValid():
                            dt = QDateTime.fromString(val, "yyyy-MM-dd HH:mm")
                        if not dt.isValid():
                            dt = QDateTime.fromString(val, "dd-MM-yyyy HH:mm:ss")
                        if dt.isValid():
                            converted_val = dt

                categories_list.append(QgsRendererCategory(converted_val, symbol, label))

            categories_list.append(QgsRendererCategory(None, default_symbol.clone(), self.tr("Pozostałe")))

            if categories_list:
                renderer = QgsCategorizedSymbolRenderer(prop, categories_list)
                renderer.setSourceSymbol(default_symbol.clone())
                layer.setRenderer(renderer)
            else:
                layer.setRenderer(QgsSingleSymbolRenderer(default_symbol))

        else:
            # Jeśli brak klasyfikacji, używamy standardowego Single Symbol
            layer.setRenderer(QgsSingleSymbolRenderer(default_symbol))

        # Etykiety
        if style_web.get('labels'):
            self.apply_usemaps_labels(layer, style_web['labels'], data)

        layer.triggerRepaint()

    def _create_label_settings(self, labels_cfg: dict, geom_type: int) -> QgsPalLayerSettings:
        """ Konfiguracja etykiet """
        settings = QgsPalLayerSettings()

        fields_list = [f'"{atr}"' for atr in labels_cfg.get('attributes', []) if atr]

        # Gdy atrybutów w etykiecie web jest więcej niż 1
        if len(fields_list) > 1:
            settings.isExpression = True
            settings.fieldName = "concat(" + ", ' ', ".join(fields_list) + ")"
        else:
            settings.fieldName = next((atr for atr in labels_cfg.get('attributes', []) if atr), '')

        text_format = QgsTextFormat()
        text_format.setSize(labels_cfg.get('font-size', 12) * 0.85)
        text_format.setSizeUnit(QgsUnitTypes.RenderPoints)
        text_format.setColor(QColor(labels_cfg.get('font-color', '#000000')))

        if labels_cfg.get('font-weight') == 'bold':
            font = text_format.font()
            font.setBold(True)
            text_format.setFont(font)

        if labels_cfg.get('stroke-visible', False):
            buffer = text_format.buffer()
            buffer.setEnabled(True)
            buffer.setColor(QColor(labels_cfg.get('stroke-color', '#FFFFFF')))
            buffer.setSize(labels_cfg.get('stroke-width', 1.0) * 0.75)
            buffer.setSizeUnit(QgsUnitTypes.RenderPoints)
            text_format.setBuffer(buffer)

        settings.setFormat(text_format)

        # Offsety
        settings.xOffset = labels_cfg.get('offset-x', 0) * 0.75
        settings.yOffset = labels_cfg.get('offset-y', 0) * 0.75

        # Pozycjonowanie zależne od geometrii
        if geom_type == QgsWkbTypes.PolygonGeometry:
            settings.placement = QgsPalLayerSettings.AroundPoint
        elif geom_type == QgsWkbTypes.LineGeometry:
            settings.placement = QgsPalLayerSettings.Line
            settings.placementFlags = QgsPalLayerSettings.OnLine | QgsPalLayerSettings.MapOrientation

        return settings

    def apply_usemaps_labels(self, layer: QgsVectorLayer, labels_cfg: dict, data: dict) -> None:
        """ Aplikuje etykietowanie """
        if labels_cfg and any(labels_cfg.get('attributes', [])):
            layer.setLabeling(QgsVectorLayerSimpleLabeling(
                self._create_label_settings(labels_cfg, layer.geometryType())
            ))
            layer.setLabelsEnabled(True)
        else:
            layer.setLabelsEnabled(False)

    def getFeatures(self):
        """ Wysyłanie żądania o obiekty warstwy """
        self.time = time.time()
        self._set_loading(True)
        CONNECTION.post_binary(
            f'/api/v2/datasources-download/{self.datasource_name}'
            f'?format=gpkg&layer_id={self.id}&attributes_use_verbose_names=false',
            payload={"data": {"attributes": [
                f['name']
                for f in self.datasource.attributes_schema.get('attributes', [])
                if f['name'] != self.datasource.geom_column_name
            ],
            "features_filter": self.filter_expression if self.filter_expression else {}
            }},
            callback=self.on_features.emit,
            error_callback=self._on_download_error,
        )

    def _build_relation_reverse_lookups(self) -> dict:
        """Buduje odwrócone mapowania dla pól Value Relation oraz Value Map"""
        if not self.layers:
            return {}

        layer = self.layers[0]
        lookups = {}
        for i, field in enumerate(layer.fields()):
            setup = layer.editorWidgetSetup(i)

            if setup.type() == 'ValueMap':
                lookups[field.name()] = {
                    str(text): value
                    for entry in setup.config().get('map', [])
                    for text, value in entry.items()
                    if text and value not in (None, NULL)
                }
                continue

            if setup.type() != 'ValueRelation':
                continue

            config = setup.config()
            helper = QgsProject.instance().mapLayer(config.get('Layer', ''))

            if not helper or not config.get('Key', '') or not config.get('Value', ''):
                continue

            lookups[field.name()] = {
                str(feat[config.get('Value')]): feat[config.get('Key')]
                for feat in helper.getFeatures()
                if feat[config.get('Value')] is not None
            }

        return {k: v for k, v in lookups.items() if v}

    def _resolve_attribute(self, src_attrs: list, instruction: tuple, reverse_lookups: dict) -> Any:
        """Mapuje wartość z GPKG na wartość docelową warstwy"""
        src_index, field_name, field_type, is_numeric = instruction

        if src_index == -1:
            return NULL

        value = src_attrs[src_index]
        if value in (None, NULL):
            return NULL

        if lookup := reverse_lookups.get(field_name):
            value = lookup.get(str(value), value)

        if not is_numeric or isinstance(value, (int, float)):
            return value

        try:
            return float(value) if field_type == QVariant.Double else int(value)
        except (TypeError, ValueError):
            return NULL

    def onFeatures(self, data: bytes):
        """ Odbiór binarnego GPKG, zapis do pliku tymczasowego """
        if not self.layers:
            self._set_loading(False)
            return

        if getattr(self, 'task', None):
            try:
                if self.task.status() in (
                    QgsTask.TaskStatus.Queued,
                    QgsTask.TaskStatus.OnHold,
                    QgsTask.TaskStatus.Running,
                ):
                    self.task.cancel()
            except RuntimeError:
                pass
            self.task = None

        tmp_fd, tmp_path = tempfile.mkstemp(suffix='.gpkg')
        try:
            os.write(tmp_fd, data)
        finally:
            os.close(tmp_fd)

        self.message(
            self.tr('Pobrano dane warstwy: {}, czas: {:.5f}s').format(
                self.layers[0].name(), time.time() - self.time
            ),
            level=Qgis.MessageLevel.Success,
            duration=5,
        )

        self.task = QgsTask.fromFunction(
            self.tr('Wczytywanie obiektów'),
            self.parseGpkgFeatures,
            on_finished=self.applyParsedFeatures,
            gpkg_path=tmp_path,
            reverse_lookups=self._build_relation_reverse_lookups(),
        )
        self._set_loading(True)
        QgsApplication.taskManager().addTask(self.task)

    def onReload(self) -> None:
        """Przeładowanie obiektów warstwy"""
        if not self.layers:
            return

        self._reload_layer_metadata()
        self.time = time.time()
        self._set_loading(True)
        CONNECTION.post_binary(
            f'/api/v2/datasources-download/{self.datasource_name}'
            f'?format=gpkg&layer_id={self.id}&attributes_use_verbose_names=false',
            payload={"data": {"attributes": [
                f['name']
                for f in self.datasource.attributes_schema.get('attributes', [])
                if f['name'] != self.datasource.geom_column_name
            ],
            "features_filter": self.filter_expression if self.filter_expression else {}
            }},
            callback=self.on_features.emit,
            error_callback=self._on_download_error,
        )

    def buildDestinationFields(self) -> QgsFields:
        """ Buduje strukturę pól warstwy na podstawie schematu formularza. """
        type_mapping = {
            'decimal': QVariant.Double,
            'float': QVariant.Double,
            'integer': QVariant.LongLong,
            'boolean': QVariant.Bool,
            'date': QVariant.Date,
            'datetime': QVariant.DateTime,
            'time': QVariant.Time,
        }

        dest_fields = QgsFields()

        for name in self.valid_fields:
            field = self.fields.get(name)
            if not field:
                continue
            if name == self.datasource.geom_column_name:
                continue

            data_type = field.get('data_type', {}).get('name', 'string')
            dest_fields.append(QgsField(name, type_mapping.get(data_type, QVariant.String)))

        return dest_fields

    def parseGpkgFeatures(self, task: QgsTask, gpkg_path: str, reverse_lookups: dict = None):
        """ Otwiera GPKG przez OGR i buduje obiekty (wątek roboczy) """
        try:
            gpkg_layer = QgsVectorLayer(gpkg_path, '_gpkg_tmp', 'ogr')

            if not gpkg_layer.isValid() or task.isCanceled():
                return

            dest_fields = self.buildDestinationFields()
            gpkg_fields = gpkg_layer.fields()

            mapping_instructions = tuple(
                (gpkg_fields.indexFromName(field.name()), field.name(), field.type(), field.isNumeric())
                for field in dest_fields
            )

            features_to_add = []
            reverse_lookups = reverse_lookups or {}
            step_multiplier = 100.0 / (gpkg_layer.featureCount() or 1)

            for idx, src_feat in enumerate(gpkg_layer.getFeatures()):
                if task.isCanceled():
                    return

                dest_feat = QgsFeature(dest_fields)
                dest_feat.setGeometry(src_feat.geometry())
                src_attrs = src_feat.attributes()

                dest_feat.setAttributes([
                    self._resolve_attribute(src_attrs, inst, reverse_lookups)
                    for inst in mapping_instructions
                ])

                features_to_add.append(dest_feat)

                if not idx % 500:
                    try:
                        task.setProgress(idx * step_multiplier)
                    except RuntimeError:
                        pass

            return {'fields': dest_fields, 'features': features_to_add}

        finally:
            gpkg_layer = None
            try:
                os.unlink(gpkg_path)
            except OSError as e:
                self.log(f'Nie udało się usunąć pliku tymczasowego {gpkg_path}: {e}')

    def applyParsedFeatures(self, exception, result=None) -> None:
        """ Kopiuje sparsowane features do memory layer (wątek główny) """
        try:
            if exception is not None:
                self.log(f'Błąd parsowania GPKG: {exception}')
                return

            if not result or not self.layers:
                return

            dest_fields = result['fields']
            features_to_add = result['features']

            for layer in self.layers:
                provider = layer.dataProvider()
                provider.deleteAttributes([i for i in range(layer.fields().count())])
                provider.addAttributes([field for field in dest_fields])
                layer.updateFields()

                provider.truncate()
                provider.addFeatures(features_to_add)
                layer.updateExtents(True)

            self.zoomToExtent(self.layers[0])
            self.features_loaded.emit(self.layers[0])
            self.layers[0].reload()
            self.layers[0].triggerRepaint()

        finally:
            self.task = None
            self._set_loading(False)

    def _on_parent_changed_clear_child(self, feature_id: int, field_idx: int, new_value: Any) -> None:
        """Czyści wartości powiązanych pól podrzędnych w przypadku zmiany wartości w polu nadrzędnym"""
        layer = self.sender()
        if not layer:
            return

        changed_field = layer.fields().field(field_idx).name()
        if changed_field in self._clear_dependencies:
            for child_field in self._clear_dependencies[changed_field]:
                child_idx = layer.fields().indexFromName(child_field)
                if child_idx != -1 and layer.getFeature(feature_id).attribute(child_idx) not in (None, NULL, ''):
                    layer.changeAttributeValue(feature_id, child_idx, NULL)
            layer.updatedFields.emit()

    def setLayerAttributeForm(self, layer: QgsVectorLayer, form_schema: dict) -> None:
        """Konfiguruje formularz atrybutów dla warstwy, opierając się na przekazanym schemacie i ustawieniach relacji"""
        table_config = QgsAttributeTableConfig()
        table_config.update(layer.fields())
        layer.setAttributeTableConfig(table_config)

        config = layer.editFormConfig()
        id_field = layer.fields().indexFromName(self.datasource.id_column_name)
        layer.setFieldAlias(id_field, self.tr('Identyfikator'))
        config.setReadOnly(id_field, True)

        if form_schema and form_schema.get('elements'):
            config.clearTabs()
            config.setLayout(QgsEditFormConfig.EditorLayout.TabLayout)

            for element in form_schema['elements']:
                tab = QgsAttributeEditorContainer(element.get('label', ''), None)
                tab.setType(Qgis.AttributeEditorContainerType.Tab)

                for idx, inner_element in enumerate(element.get('elements', [])):
                    attr = inner_element['attribute']
                    field_id = layer.fields().indexFromName(attr)

                    if field_id != -1:
                        layer.setFieldAlias(field_id, inner_element.get('label', ''))
                        if inner_element.get('required') and field_id != id_field:
                            layer.setFieldConstraint(
                                field_id,
                                QgsFieldConstraints.Constraint.ConstraintNotNull,
                                QgsFieldConstraints.ConstraintStrength.ConstraintStrengthHard
                            )

                    if isinstance(inner_element.get('default_value_policy'), dict):
                        val = inner_element.get('default_value_policy').get('value')
                        self.default_values[attr] = val
                        if val is not None and field_id != -1:
                            if isinstance(val, str):
                                layer.setDefaultValueDefinition(field_id, QgsDefaultValue(f"'{val}'"))
                            else:
                                layer.setDefaultValueDefinition(field_id, QgsDefaultValue(str(val)))

                    tab.addChildElement(QgsAttributeEditorField(attr, idx, tab))
                config.addTab(tab)

        for attribute in self.datasource.attributes_schema.get('attributes', []):
            field_id = layer.fields().indexFromName(attribute['name'])
            config.setReadOnly(field_id, attribute.get('read_only'))

            if attribute.get('type') == 'dict' and attribute.get('allowed_values'):
                self.setWidgetType(layer, {v: v for v in attribute['allowed_values']}, field_id)

            elif attribute.get('type') == 'relation' and 'parent' not in attribute['name']:
                relation = attribute.get('relation', {})

                if relation.get('filter_expression'):
                    parent_field = next(
                        (re.search(r'{{(.*?)}}', str(val)).group(1)
                         for k, val in json.loads(re.sub(r'({{[^}]+}})', r'"\1"', relation.get('filter_expression', '{}'))).items()
                         if '$EQUAL' in k and re.search(r'{{(.*?)}}', str(val))),
                        None
                    )
                    if parent_field:
                        self._clear_dependencies.setdefault(parent_field, set()).add(attribute['name'])
                        try:
                            layer.attributeValueChanged.disconnect(self._on_parent_changed_clear_child)
                        except TypeError:
                            pass
                        layer.attributeValueChanged.connect(self._on_parent_changed_clear_child)

                if helper_layer := self._get_or_create_helper_layer(
                    relation.get('data_source', ''),
                    relation.get('attribute', ''),
                    relation.get('representation', ''),
                ):
                    self._setup_value_relation(layer, field_id, attribute, helper_layer)
                    continue

                if cached := (RELATION_VALUES_MAPPING_REGISTRY
                    .get(relation.get('data_source', ''), {})
                    .get(relation.get('attribute', ''), {})
                    .get(relation.get('representation', ''))
                ):
                    self.setWidgetType(layer, {d['text']: d['value'] for d in cached}, field_id)

        layer.setEditFormConfig(config)

    def _get_or_create_helper_layer(self, datasource_name: str, key_attr: str, repr_attr: str) -> Optional[QgsVectorLayer]:
        """Pobiera z rejestru lub tworzy nową pomocniczą warstwę bez geometrii dla relacji wartości"""
        if not datasource_name or not key_attr or not repr_attr:
            return None

        registry_key = f'_helper_layer_{datasource_name}'

        if registry_key in DATA_SOURCE_REGISTRY:
            cached_layer = DATA_SOURCE_REGISTRY[registry_key]

            if cached_layer is None:
                return None
            try:
                if cached_layer.isValid() and cached_layer.id() in QgsProject.instance().mapLayers():
                    return cached_layer
            except RuntimeError:
                pass

        list(
            QgsProject.instance().removeMapLayer(layer.id())
            for layer in QgsProject.instance().mapLayersByName(datasource_name)
            if layer.providerType() == 'memory' and layer.geometryType() == QgsWkbTypes.NullGeometry
        )

        ds_meta = CONNECTION.get(f'/api/v2/datasources/{datasource_name}', sync=True)
        if not ds_meta or not ds_meta.get('data'):
            DATA_SOURCE_REGISTRY[registry_key] = None
            return None

        helper = QgsVectorLayer(
            'NoGeometry?field=' + '&field='.join(
                f"{attr['name']}:{'integer' if attr.get('data_type', {}).get('name') == 'integer' else 'double' if attr.get('data_type', {}).get('name') in ('decimal', 'float') else 'string(999999)'}"
                for attr in ds_meta['data']['attributes_schema']['attributes']
                if attr.get('data_type', {}).get('name') != 'geometric' and attr['name'] != 'geom'
                # dla użytkowników pobieramy tylko id i nazwę (bez danych wrażliwych)
                and (datasource_name != 'users_users' or attr['name'] in ('id', 'name'))
            ),
            datasource_name,
            'memory'
        )

        if not helper.isValid():
            DATA_SOURCE_REGISTRY[registry_key] = None
            return None

        # Wyłączenie komunikatu QGIS przy zapisie projektu
        helper.setCustomProperty("skipMemoryLayersCheck", 1)
        QgsProject.instance().addMapLayer(helper, False)

        features_resp = CONNECTION.post(
            f'/api/v2/datasources-features/read/{datasource_name}?with_geometry=false',
            payload={"data": {
                "filter_expression": {},
                # dla użytkowników API zwraca tylko id i nazwę (bez danych wrażliwych)
                **({"attributes": ["name"]} if datasource_name == 'users_users' else {})
            }},
            sync=True
        )

        if not features_resp or not (features_resp.get('data') or {}).get('features'):
            QgsProject.instance().removeMapLayer(helper.id())
            DATA_SOURCE_REGISTRY[registry_key] = None
            return None

        def create_feature(feat_dict, fields_ref=helper.fields(), id_name=ds_meta['data']['attributes_schema']['id_name']):
            props = {**feat_dict.get('properties', {}), id_name: feat_dict.get('id')}
            qf = QgsFeature(fields_ref)
            qf.setAttributes([
                json.dumps(props.get(field.name())) if isinstance(props.get(field.name()), (dict, list)) else props.get(field.name())
                for field in fields_ref
            ])
            return qf

        helper.dataProvider().addFeatures(
            list(create_feature(feat) for feat in features_resp['data'].get('features', []))
        )

        helper.updateExtents()
        helper.dataChanged.emit()
        helper.triggerRepaint()

        DATA_SOURCE_REGISTRY[registry_key] = helper
        return helper

    def _setup_value_relation(self, layer: QgsVectorLayer, field_id: int, attribute: dict, helper_layer: QgsVectorLayer) -> None:
        """ Ustawia powiązanie wartości (Value Relation) w formularzu na podstawie konfiguracji atrybutu i warstwy pomocniczej. """
        relation = attribute.get('relation', {})
        filter_expr_str = relation.get('filter_expression') or '{}'
        filter_expr_value = relation.get('filter_expression_value') or 'attribute'
        attrs = self.datasource.attributes_schema.get('attributes', [])

        filter_expression = None
        parent_field = None
        try:
            equal_cond = next(
                (v for k, v in json.loads(
                    re.sub(r'({{[^}]+}})', r'"\1"', filter_expr_str)
                ).items() if '$EQUAL' in k),
                {}
            )
            for key, val in equal_cond.items():
                m = re.search(r'{{(.*?)}}', val)
                if not m:
                    continue
                parent_field = m.group(1)
                child_col = key.split('.')[-1]

                if filter_expr_value == 'representation':
                    parent_ds = next(
                        (a.get('relation', {}).get('data_source', '')
                         for a in attrs if a.get('name') == parent_field), '')
                    parent_key = next(
                        (a.get('relation', {}).get('attribute', '')
                         for a in attrs if a.get('name') == parent_field), '')
                    parent_repr = next(
                        (a.get('relation', {}).get('representation', '')
                         for a in attrs if a.get('name') == parent_field), '')
                    filter_expression = (
                        f'"{child_col}" = attribute('
                        f"get_feature('{parent_ds}', '{parent_key}', current_value('{parent_field}')), "
                        f"'{parent_repr}')"
                    )
                else:
                    filter_expression = f'"{child_col}" = current_value(\'{parent_field}\')'
                break
        except Exception as e:
            self.log(e)

        key_name = relation.get('attribute')
        value_name = relation.get('representation')

        if not filter_expression and key_name == value_name:
            unique_values = {
                feat[value_name]
                for feat in helper_layer.getFeatures()
                if feat[value_name] not in (None, NULL, '')
            }
            self.setWidgetType(layer, {value: value for value in sorted(unique_values, key=str)}, field_id)
            return

        config = {
            'Layer': helper_layer.id(),
            'Key': key_name,
            'Value': value_name,
            'AllowNull': True,
            'OrderByValue': True,
        }
        if filter_expression:
            config['FilterExpression'] = filter_expression

        layer.setEditorWidgetSetup(field_id, QgsEditorWidgetSetup('ValueRelation', config))

    def setWidgetType(self, layer: QgsVectorLayer, dict_values: dict, field_id: int) -> None:
        """ Ustawianie typu atrybutu w formularzu atrybutów """
        value_map = [{"": NULL}]
        value_map.extend({str(text): str(value)} for text, value in dict_values.items())
        setup = QgsEditorWidgetSetup(
            'ValueMap', {'map': value_map})
        layer.setEditorWidgetSetup(field_id, setup)

    def getFeaturesDbIds(self, qgis_ids: list, layer: QgsVectorLayer) -> list:
        return [f[self.datasource.id_column_name] for f in layer.dataProvider().getFeatures( QgsFeatureRequest().setFilterFids( qgis_ids ))]

    def manageFeatures(self):
        layer = self.sender()
        edit_buffer = layer.editBuffer()

        payload = {'data_source_name': self.datasource_name, 'layer_id': self.id}

        to_add = self.addFeatures(edit_buffer)
        if to_add:
            payload['insert'] = to_add

        to_update = self.updateFeatures(layer, edit_buffer)
        if to_update:
            payload['update'] = to_update

        to_delete = self.deleteFeatures(layer, edit_buffer)
        if to_delete:
            payload['delete'] = to_delete

        if to_delete:
            payload['delete']['features_ids'] = self.getFeaturesDbIds(
                to_delete['qgis_features_ids'], layer)

        response = CONNECTION.post(
            f"/api/dataio/data_sources/{self.datasource_name}/features/edit?layer_id={self.id}",
            {"data": payload}, callback=self.afterModify, sync=True
        )
        if response and response.get('error'):
            errors = response.get('errors')
            if not errors and isinstance(response.get('parameters'), dict):
                errors = response.get('parameters').get('errors')

            msg_to_show = response.get('error_message', 'Wystąpił nieznany błąd')

            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    msg_to_show = first_err.get('error_message', first_err.get('message', str(first_err)))
                else:
                    msg_to_show = str(first_err)
            elif errors and isinstance(errors, dict):
                msg_to_show = str(errors)

            self.message(msg_to_show, level=Qgis.MessageLevel.Critical, duration=10)
            self.on_reload.emit(True)

    def afterModify(self, data: dict):
        if data.get("error"):
            self.message(data.get("error_message"), level=Qgis.MessageLevel.Critical)
            return

        self.message(self.tr('Pomyślnie zmodyfikowano dane warstwy: {}').format(self.layers[0].name()),
                        level=Qgis.MessageLevel.Success, duration=5)
        self.on_reload.emit(True)

    def addFeatures(self, edit_buffer):
        """ Dodanie nowych obiektów do warstwy użytkownika """
        added_features = edit_buffer.addedFeatures().values()

        features_data = []

        for feature in added_features:
            if feature.hasGeometry():
                f = feature.__geo_interface__
                if f['geometry']['type'].lower() != self.geometry_type.lower():
                    f['geometry']['type'] = self.geometry_type
                    f['geometry']['coordinates'] = [f['geometry']['coordinates']]
                properties = {k: self.sanetize_data_type(v) if v != NULL else None for k,
                              v in f['properties'].items()}
                geometry = f['geometry']
                geometry.update({'crs': {
                    'type': 'name',
                    'properties': {
                        'name': f'EPSG:{self.srid}'
                    }
                }})
                properties.update({self.datasource.geom_column_name: geometry})
                features_data.append(properties)
            else:
                attributes = feature.attributes()
                names = feature.fields().names()
                properties = {name: self.sanetize_data_type(val) if val != NULL else None
                              for name, val in zip(names, attributes)}

                features_data.append(properties)

        return features_data

    def deleteFeatures(self, layer, edit_buffer):
        qgis_deleted_features_ids = edit_buffer.deletedFeatureIds()
        if not qgis_deleted_features_ids:
            return {}

        return {'qgis_features_ids': qgis_deleted_features_ids}

    def updateFeatures(self, layer, edit_buffer):
        changed_attributes = edit_buffer.changedAttributeValues()
        changed_geometries = edit_buffer.changedGeometries()

        fids = list(set(list(changed_attributes.keys()) +
                    list(changed_geometries.keys())))

        features = []

        for feature in layer.getFeatures(fids):
            if feature.hasGeometry():
                f = feature.__geo_interface__
                if f['geometry']['type'].lower() != self.geometry_type.lower():
                    f['geometry']['type'] = self.geometry_type
                    f['geometry']['coordinates'] = [f['geometry']['coordinates']]
                properties = {k: self.sanetize_data_type(v) if v != NULL else None for k,
                              v in f['properties'].items()}
                geometry = f['geometry']
                geometry.update({'crs': {
                    'type': 'name',
                    'properties': {
                        'name': f'EPSG:{self.srid}'
                    }
                }})
                properties.update({self.datasource.geom_column_name: geometry})

                features.append({
                    'properties': properties,
                    'fid': f['properties'].pop(self.datasource.id_column_name),
                    'qgis_id': feature.id()
                })

            else:
                attributes = feature.attributes()
                names = feature.fields().names()
                properties = {name: self.sanetize_data_type(val) if val != NULL else None
                              for name, val in zip(names, attributes)}

                features.append({
                    'properties': properties,
                    'fid': properties[self.datasource.id_column_name],
                    'qgis_id': feature.id()
                })

        return features

    def sanetize_data_type(self, value: Any) -> Any:
        if isinstance(value, QDateTime):
            value = value.toString('yyyy-MM-dd hh:mm:ss')
        elif isinstance(value, QDate):
            value = value.toString('yyyy-MM-dd')
        elif isinstance(value, QTime):
            value = value.toString('hh:mm:ss')
        return value
