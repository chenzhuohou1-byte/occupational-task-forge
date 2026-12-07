# Synthetic GUI smoke for actual `qgis --code`, NOT `python script.py`.
# Use the host launcher and persistent /results mount; no task or scoring assets.
from pathlib import Path
import json
import os
import traceback

from qgis.core import Qgis, QgsApplication, QgsFeature, QgsGeometry, QgsVectorLayer, QgsProject
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import QAction, QApplication, QPushButton, QLabel
from qgis.utils import iface


_save_timer = None
_save_checks = 0


def confirm_synthetic_save():
    # Only this test's expected save confirmation; never discard data or force process exit.
    global _save_checks
    _save_checks += 1
    dialog = QApplication.activeModalWidget()
    root = Path(os.environ.get('ALE_QGIS_SMOKE_OUT', '/results'))
    if dialog is not None and dialog.windowTitle() in {'Save Project', 'Close Project'}:
        for button in dialog.findChildren(QPushButton):
            if button.text().replace('&', '').strip() == 'Save':
                _save_timer.stop()
                (root / 'save-confirm.json').write_text(json.dumps({'clickedSave': True, 'checks': _save_checks}))
                button.click()
                return
    if _save_checks >= 40:
        _save_timer.stop()
        (root / 'save-confirm.json').write_text(json.dumps({'clickedSave': False, 'checks': _save_checks, 'modalTitle': dialog.windowTitle() if dialog else None, 'buttons': [b.text() for b in dialog.findChildren(QPushButton)] if dialog else [], 'labels': [l.text() for l in dialog.findChildren(QLabel)] if dialog else [], 'projectFile': QgsProject.instance().fileName(), 'projectDirty': QgsProject.instance().isDirty()}))


def run_smoke():
    root = Path(os.environ.get('ALE_QGIS_SMOKE_OUT', '/results'))
    root.mkdir(parents=True, exist_ok=True)
    app = QgsApplication.instance()
    try:
        assert app is not None and iface is not None, 'Must run inside real QGIS desktop process'
        assert iface.mainWindow().isVisible(), 'Actual desktop main window not visible'
        assert Qgis.QGIS_VERSION.startswith('3.40.6'), Qgis.QGIS_VERSION
        from processing.core.Processing import Processing
        import processing
        Processing.initialize()
        for ident in ('native:joinattributesbylocation', 'native:savefeatures'):
            assert app.processingRegistry().algorithmById(ident) is not None, ident
        points = QgsVectorLayer('Point?crs=EPSG:4269&field=toy_id:integer', 'toy_points', 'memory')
        zones = QgsVectorLayer('Polygon?crs=EPSG:4269&field=toy_zone:string', 'toy_zones', 'memory')
        assert points.isValid() and zones.isValid()
        for number, wkt in ((1, 'POINT(-100 30)'), (2, 'POINT(-90 30)')):
            feature = QgsFeature(points.fields())
            feature.setAttributes([number])
            feature.setGeometry(QgsGeometry.fromWkt(wkt))
            assert points.dataProvider().addFeatures([feature])[0]
        feature = QgsFeature(zones.fields())
        feature.setAttributes(['TEST-A'])
        feature.setGeometry(QgsGeometry.fromWkt('POLYGON((-101 29,-99 29,-99 31,-101 31,-101 29))'))
        assert zones.dataProvider().addFeatures([feature])[0]
        output = root / 'desktop_join.gpkg'
        joined = processing.run('native:joinattributesbylocation', {'INPUT': points, 'JOIN': zones,
                                'PREDICATE': [0], 'JOIN_FIELDS': ['toy_zone'], 'METHOD': 0,
                                'DISCARD_NONMATCHING': True, 'PREFIX': '', 'OUTPUT': str(output)})
        loaded = iface.addVectorLayer(str(joined['OUTPUT']), 'toy_desktop_join', 'ogr')
        assert loaded is not None and loaded.isValid() and loaded.featureCount() == 1
        assert loaded.crs().authid() == 'EPSG:4269'
        row = next(loaded.getFeatures())
        assert row['toy_id'] == 1 and row['toy_zone'] == 'TEST-A'
        saved = processing.run('native:savefeatures', {'INPUT': zones, 'OUTPUT': str(root / 'desktop_zones.gpkg')})
        assert Path(saved['OUTPUT']).is_file()
        result = {'status': 'PASS', 'QGIS': Qgis.QGIS_VERSION, 'actualDesktopWindowVisible': True,
                  'nativeSpatialJoin': 'one expected toy point', 'QGISGeoPackageExport': True,
                  'CRS': 'EPSG:4269', 'artifacts': [str(output), str(root / 'desktop_zones.gpkg')],
                  'originalTaskDataUsed': False}
        project = QgsProject.instance()
        assert project.write(str(root / 'smoke.qgz')), 'Native project save failed'
        # Exercise a normal Save confirmation explicitly in this disposable profile.
        project.setDirty(True)
        iface.zoomToActiveLayer()
        QApplication.processEvents()
        assert iface.mainWindow().grab().save(str(root / 'desktop.png')), 'Screenshot save failed'
        (root / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        # Keep normal save dialogs enabled; confirm Save, never Discard or force exit.
        action = iface.mainWindow().findChild(QAction, 'mActionExit')
        assert action is not None, 'Desktop Exit action unavailable'
        # Invoke the application's own Exit action after this callback unwinds.
        global _save_timer
        _save_timer = QTimer(app)
        _save_timer.setInterval(250)
        _save_timer.timeout.connect(confirm_synthetic_save)
        _save_timer.start()
        QTimer.singleShot(250, action.trigger)
    except Exception:
        (root / 'result.json').write_text(json.dumps({'status': 'FAULT', 'error': traceback.format_exc()}, indent=2) + '\n')
        if app is not None:
            app.exit(1)
        else:
            raise


QTimer.singleShot(1000, run_smoke)
