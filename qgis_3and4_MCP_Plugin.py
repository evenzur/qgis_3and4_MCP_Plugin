import os
import io
import sys
import json
import socket
import traceback
from qgis.core import (
    Qgis, QgsProject, QgsApplication, QgsVectorLayer, QgsRasterLayer,
    QgsMapLayer, QgsMapSettings, QgsMapRendererParallelJob,
    QgsCoordinateReferenceSystem, QgsMessageLog
)
from qgis.gui import *
from qgis.PyQt.QtCore import QObject, QTimer, Qt, QSize
from qgis.PyQt.QtWidgets import QWidget
from qgis.PyQt.QtGui import QAction, QIcon, QColor
from qgis.utils import active_plugins


# ---------------------------------------------------------------------------
# QGIS 3 / 4 compatibility helpers
# ---------------------------------------------------------------------------

def _qgis_major_version():
    """Return the QGIS major version as an integer (3 or 4)."""
    try:
        return int(Qgis.version().split(".")[0])
    except Exception:
        return 3  # safe fallback


_QGIS_MAJOR = _qgis_major_version()


def _is_vector_layer(layer):
    """Check whether *layer* is a vector layer (works on QGIS 3 and 4)."""
    if _QGIS_MAJOR >= 4:
        return layer.type() == Qgis.LayerType.Vector
    return layer.type() == QgsMapLayer.VectorLayer


def _is_raster_layer(layer):
    """Check whether *layer* is a raster layer (works on QGIS 3 and 4)."""
    if _QGIS_MAJOR >= 4:
        return layer.type() == Qgis.LayerType.Raster
    return layer.type() == QgsMapLayer.RasterLayer


def _geometry_type_str(geometry):
    """Return a human-readable string for the geometry type."""
    gt = geometry.type()
    # In QGIS 4 this is Qgis.GeometryType enum; in 3 it's an int.
    # Converting to int works on both versions.
    _type_names = {0: "Point", 1: "Line", 2: "Polygon", 3: "Unknown", 4: "Null"}
    return _type_names.get(int(gt), str(gt))


def _msg_level(level_name):
    """Return the Qgis message level constant by name ('Critical', 'Warning', 'Info')."""
    if _QGIS_MAJOR >= 4:
        return getattr(Qgis.MessageLevel, level_name)
    return getattr(Qgis, level_name)



# ---------------------------------------------------------------------------
# Socket server running inside QGIS
# ---------------------------------------------------------------------------

class QgisMCPServer(QObject):
    """Server class to handle socket connections and execute QGIS commands"""

    def __init__(self, host='localhost', port=9876, iface=None):
        super().__init__()
        self.host = host
        self.port = port
        self.iface = iface
        self.running = False
        self.socket = None
        self.client = None
        self.buffer = b''
        self.timer = None

    def start(self):
        """Start the server"""
        self.running = True
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            self.socket.bind((self.host, self.port))
            self.socket.listen(1)
            self.socket.setblocking(False)

            self.timer = QTimer()
            self.timer.timeout.connect(self.process_server)
            self.timer.start(100)

            QgsMessageLog.logMessage(
                f"QGIS MCP server started on {self.host}:{self.port} (QGIS {_QGIS_MAJOR}.x)",
                "QGIS 3&4 MCP",
            )
            return True
        except Exception as e:
            QgsMessageLog.logMessage(
                f"Failed to start server: {str(e)}", "QGIS 3&4 MCP", _msg_level("Critical")
            )
            self.stop()
            return False

    def stop(self):
        """Stop the server"""
        self.running = False

        if self.timer:
            self.timer.stop()
            self.timer = None

        if self.socket:
            self.socket.close()
        if self.client:
            self.client.close()

        self.socket = None
        self.client = None
        QgsMessageLog.logMessage("QGIS MCP server stopped", "QGIS 3&4 MCP")

    def process_server(self):
        """Process server operations (called by timer)"""
        if not self.running:
            return

        try:
            # Accept new connections
            if not self.client and self.socket:
                try:
                    self.client, address = self.socket.accept()
                    self.client.setblocking(False)
                    QgsMessageLog.logMessage(f"Connected to client: {address}", "QGIS 3&4 MCP")
                except BlockingIOError:
                    pass
                except Exception as e:
                    QgsMessageLog.logMessage(
                        f"Error accepting connection: {str(e)}",
                        "QGIS 3&4 MCP",
                        _msg_level("Warning"),
                    )

            # Process existing connection
            if self.client:
                try:
                    try:
                        data = self.client.recv(8192)
                        if data:
                            self.buffer += data
                            try:
                                command = json.loads(self.buffer.decode('utf-8'))
                                self.buffer = b''
                                response = self.execute_command(command)
                                response_json = json.dumps(response)
                                self.client.sendall(response_json.encode('utf-8'))
                            except json.JSONDecodeError:
                                pass  # incomplete data
                        else:
                            QgsMessageLog.logMessage("Client disconnected", "QGIS 3&4 MCP")
                            self.client.close()
                            self.client = None
                            self.buffer = b''
                    except BlockingIOError:
                        pass
                    except Exception as e:
                        QgsMessageLog.logMessage(
                            f"Error receiving data: {str(e)}",
                            "QGIS 3&4 MCP",
                            _msg_level("Warning"),
                        )
                        self.client.close()
                        self.client = None
                        self.buffer = b''

                except Exception as e:
                    QgsMessageLog.logMessage(
                        f"Error with client: {str(e)}",
                        "QGIS 3&4 MCP",
                        _msg_level("Warning"),
                    )
                    if self.client:
                        self.client.close()
                        self.client = None
                    self.buffer = b''

        except Exception as e:
            QgsMessageLog.logMessage(
                f"Server error: {str(e)}", "QGIS 3&4 MCP", _msg_level("Critical")
            )

    def execute_command(self, command):
        """Execute a command"""
        try:
            cmd_type = command.get("type")
            params = command.get("params", {})

            handlers = {
                "ping": self.ping,
                "get_qgis_info": self.get_qgis_info,
                "load_project": self.load_project,
                "get_project_info": self.get_project_info,
                "execute_code": self.execute_code,
                "add_vector_layer": self.add_vector_layer,
                "add_raster_layer": self.add_raster_layer,
                "get_layers": self.get_layers,
                "remove_layer": self.remove_layer,
                "zoom_to_layer": self.zoom_to_layer,
                "get_layer_features": self.get_layer_features,
                "execute_processing": self.execute_processing,
                "save_project": self.save_project,
                "render_map": self.render_map,
                "create_new_project": self.create_new_project,
            }

            handler = handlers.get(cmd_type)
            if handler:
                try:
                    QgsMessageLog.logMessage(f"Executing handler for {cmd_type}", "QGIS 3&4 MCP")
                    result = handler(**params)
                    QgsMessageLog.logMessage("Handler execution complete", "QGIS 3&4 MCP")
                    return {"status": "success", "result": result}
                except Exception as e:
                    QgsMessageLog.logMessage(
                        f"Error in handler: {str(e)}",
                        "QGIS 3&4 MCP",
                        _msg_level("Critical"),
                    )
                    traceback.print_exc()
                    return {"status": "error", "message": str(e)}
            else:
                return {"status": "error", "message": f"Unknown command type: {cmd_type}"}

        except Exception as e:
            QgsMessageLog.logMessage(
                f"Error executing command: {str(e)}",
                "QGIS 3&4 MCP",
                _msg_level("Critical"),
            )
            traceback.print_exc()
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------

    def ping(self, **kwargs):
        return {"pong": True}

    def get_qgis_info(self, **kwargs):
        return {
            "qgis_version": Qgis.version(),
            "qgis_major": _QGIS_MAJOR,
            "profile_folder": QgsApplication.qgisSettingsDirPath(),
            "plugins_count": len(active_plugins),
        }

    def get_project_info(self, **kwargs):
        project = QgsProject.instance()

        info = {
            "filename": project.fileName(),
            "title": project.title(),
            "layer_count": len(project.mapLayers()),
            "crs": project.crs().authid(),
            "layers": [],
        }

        layers = list(project.mapLayers().values())
        for i, layer in enumerate(layers):
            if i >= 10:
                break
            layer_info = {
                "id": layer.id(),
                "name": layer.name(),
                "type": self._get_layer_type(layer),
                "visible": (
                    layer.isValid()
                    and (lambda tl: tl.isVisible() if tl else False)(project.layerTreeRoot().findLayer(layer.id()))
                ),
            }
            info["layers"].append(layer_info)

        return info

    def _get_layer_type(self, layer):
        """Helper to get layer type as string (compatible with QGIS 3 & 4)."""
        if _is_vector_layer(layer):
            return f"vector_{_geometry_type_str_from_layer(layer)}"
        elif _is_raster_layer(layer):
            return "raster"
        else:
            return str(layer.type())

    def execute_code(self, code, **kwargs):
        stdout_capture = io.StringIO()
        stderr_capture = io.StringIO()

        original_stdout = sys.stdout
        original_stderr = sys.stderr

        try:
            sys.stdout = stdout_capture
            sys.stderr = stderr_capture

            namespace = {
                "qgis": Qgis,
                "Qgis": Qgis,
                "QgsProject": QgsProject,
                "iface": self.iface,
                "QgsApplication": QgsApplication,
                "QgsVectorLayer": QgsVectorLayer,
                "QgsRasterLayer": QgsRasterLayer,
                "QgsCoordinateReferenceSystem": QgsCoordinateReferenceSystem,
            }

            exec(code, namespace)

            sys.stdout = original_stdout
            sys.stderr = original_stderr

            return {
                "executed": True,
                "stdout": stdout_capture.getvalue(),
                "stderr": stderr_capture.getvalue(),
            }
        except Exception as e:
            error_traceback = traceback.format_exc()
            sys.stdout = original_stdout
            sys.stderr = original_stderr
            return {
                "executed": False,
                "error": str(e),
                "traceback": error_traceback,
                "stdout": stdout_capture.getvalue(),
                "stderr": stderr_capture.getvalue(),
            }

    def add_vector_layer(self, path, name=None, provider="ogr", **kwargs):
        if not name:
            name = os.path.basename(path)

        layer = QgsVectorLayer(path, name, provider)
        if not layer.isValid():
            raise Exception(f"Layer is not valid: {path}")

        QgsProject.instance().addMapLayer(layer)
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": self._get_layer_type(layer),
            "feature_count": layer.featureCount(),
        }

    def add_raster_layer(self, path, name=None, provider="gdal", **kwargs):
        if not name:
            name = os.path.basename(path)

        layer = QgsRasterLayer(path, name, provider)
        if not layer.isValid():
            raise Exception(f"Layer is not valid: {path}")

        QgsProject.instance().addMapLayer(layer)
        return {
            "id": layer.id(),
            "name": layer.name(),
            "type": "raster",
            "width": layer.width(),
            "height": layer.height(),
        }

    def _get_group_path(self, tree_node):
        """Return the full group path for a layer tree node (e.g. 'Group/Subgroup')."""
        parts = []
        parent = tree_node.parent()
        while parent and parent.name():
            parts.append(parent.name())
            parent = parent.parent()
        parts.reverse()
        return "/".join(parts) if parts else ""

    def get_layers(self, **kwargs):
        project = QgsProject.instance()
        root = project.layerTreeRoot()
        layers = []

        for layer_id, layer in project.mapLayers().items():
            tree_layer = root.findLayer(layer_id)
            layer_info = {
                "id": layer_id,
                "name": layer.name(),
                "type": self._get_layer_type(layer),
            }

            if tree_layer is None:
                layer_info["tree_missing"] = True
                layer_info["visible"] = False
                layer_info["group"] = ""
            else:
                layer_info["tree_missing"] = False
                layer_info["visible"] = tree_layer.isVisible()
                layer_info["group"] = self._get_group_path(tree_layer)

            if _is_vector_layer(layer):
                layer_info.update({
                    "feature_count": layer.featureCount(),
                    "geometry_type": _geometry_type_str_from_layer(layer),
                })
            elif _is_raster_layer(layer):
                layer_info.update({
                    "width": layer.width(),
                    "height": layer.height(),
                })

            layers.append(layer_info)

        return layers

    def remove_layer(self, layer_id, **kwargs):
        project = QgsProject.instance()
        if layer_id in project.mapLayers():
            project.removeMapLayer(layer_id)
            return {"removed": layer_id}
        else:
            raise Exception(f"Layer not found: {layer_id}")

    def zoom_to_layer(self, layer_id, **kwargs):
        project = QgsProject.instance()
        if layer_id in project.mapLayers():
            layer = project.mapLayer(layer_id)
            canvas = self.iface.mapCanvas()
            canvas.setExtent(layer.extent())
            canvas.refresh()
            return {"zoomed_to": layer_id}
        else:
            raise Exception(f"Layer not found: {layer_id}")

    def get_layer_features(self, layer_id, limit=10, **kwargs):
        project = QgsProject.instance()
        if layer_id not in project.mapLayers():
            raise Exception(f"Layer not found: {layer_id}")

        layer = project.mapLayer(layer_id)
        if not _is_vector_layer(layer):
            raise Exception(f"Layer is not a vector layer: {layer_id}")

        features = []
        for i, feature in enumerate(layer.getFeatures()):
            if i >= limit:
                break

            attrs = {}
            for field in layer.fields():
                val = feature.attribute(field.name())
                # Ensure JSON-serialisable (handles QVariant/NULL on both versions)
                if val is None or (hasattr(val, 'isNull') and val.isNull()):
                    attrs[field.name()] = None
                else:
                    try:
                        json.dumps(val)
                        attrs[field.name()] = val
                    except (TypeError, ValueError):
                        attrs[field.name()] = str(val)

            geom = None
            if feature.hasGeometry():
                geom = {
                    "type": _geometry_type_str(feature.geometry()),
                    "wkt": feature.geometry().asWkt(precision=4),
                }

            features.append({
                "id": feature.id(),
                "attributes": attrs,
                "geometry": geom,
            })

        return {
            "layer_id": layer_id,
            "feature_count": layer.featureCount(),
            "features": features,
            "fields": [field.name() for field in layer.fields()],
        }

    def execute_processing(self, algorithm, parameters, **kwargs):
        try:
            import processing
            from qgis.core import QgsProcessingContext, QgsProcessingFeedback
            context = QgsProcessingContext()
            context.setProject(QgsProject.instance())
            feedback = QgsProcessingFeedback()
            result = processing.run(algorithm, parameters, context=context, feedback=feedback)
            added_layers = {}
            for key, value in result.items():
                if hasattr(value, 'isValid') and value.isValid():
                    # Keep a reference on the server to prevent garbage collection
                    if not hasattr(self, '_processing_layers'):
                        self._processing_layers = []
                    self._processing_layers.append(value)
                    QgsProject.instance().addMapLayer(value, True)
                    added_layers[key] = value.id()
                else:
                    added_layers[key] = str(value)
            self.iface.mapCanvas().refresh()
            return {
                "algorithm": algorithm,
                "result": added_layers,
            }
        except Exception as e:
            raise Exception(f"Processing error: {str(e)}")

    def save_project(self, path=None, **kwargs):
        project = QgsProject.instance()
        if not path and not project.fileName():
            raise Exception("No project path specified and no current project path")

        save_path = path if path else project.fileName()
        if project.write(save_path):
            return {"saved": save_path}
        else:
            raise Exception(f"Failed to save project to {save_path}")

    def load_project(self, path, **kwargs):
        project = QgsProject.instance()
        if project.read(path):
            self.iface.mapCanvas().refresh()
            return {
                "loaded": path,
                "layer_count": len(project.mapLayers()),
            }
        else:
            raise Exception(f"Failed to load project from {path}")

    def create_new_project(self, path, **kwargs):
        project = QgsProject.instance()
        if project.fileName():
            project.clear()

        project.setFileName(path)
        self.iface.mapCanvas().refresh()

        if project.write():
            return {
                "created": f"Project created and saved successfully at: {path}",
                "layer_count": len(project.mapLayers()),
            }
        else:
            raise Exception(f"Failed to save project to {path}")

    def render_map(self, path, width=800, height=600, **kwargs):
        try:
            canvas = self.iface.mapCanvas()
            ms = QgsMapSettings()
            ms.setLayers(canvas.layers())
            ms.setExtent(canvas.extent())
            ms.setOutputSize(QSize(width, height))
            ms.setBackgroundColor(QColor(255, 255, 255))
            ms.setOutputDpi(96)

            render = QgsMapRendererParallelJob(ms)
            render.start()
            render.waitForFinished()

            img = render.renderedImage()
            if img.save(path):
                return {
                    "rendered": True,
                    "path": path,
                    "width": width,
                    "height": height,
                }
            else:
                raise Exception(f"Failed to save rendered image to {path}")

        except Exception as e:
            raise Exception(f"Render error: {str(e)}")


# ---------------------------------------------------------------------------
# Helper used by _get_layer_type / get_layers
# ---------------------------------------------------------------------------

def _geometry_type_str_from_layer(layer):
    """Return a human-readable geometry type string from a vector layer."""
    gt = layer.geometryType()
    _type_names = {0: "Point", 1: "Line", 2: "Polygon", 3: "Unknown", 4: "Null"}
    return _type_names.get(int(gt), str(gt))


# ---------------------------------------------------------------------------
# Main plugin class
# ---------------------------------------------------------------------------

class QgisMCPPlugin:
    """Main plugin class for QGIS MCP"""

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.toolbar = None
        self.server = None

    def initGui(self):
        self.toolbar = self.iface.addToolBar("MCP Server")
        self.toolbar.setObjectName("MCPServerToolbar")

        self.action = QAction("MCP", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.triggered.connect(self.toggle_server)

        self.toolbar.addAction(self.action)
        self.iface.addPluginToMenu("QGIS 3&4 MCP", self.action)

    def toggle_server(self, checked):
        if checked:
            self.server = QgisMCPServer(port=9876, iface=self.iface)
            if self.server.start():
                self.action.setText("MCP ON")
                self.iface.messageBar().pushMessage(
                    "MCP", f"Server running on port {self.server.port}", _msg_level("Info"), duration=3
                )
            else:
                self.action.setChecked(False)
                self.server = None
        else:
            if self.server:
                self.server.stop()
                self.server = None
            self.action.setText("MCP")
            self.iface.messageBar().pushMessage(
                "MCP", "Server stopped", _msg_level("Info"), duration=3
            )

    def unload(self):
        if self.server:
            self.server.stop()
            self.server = None

        self.iface.removePluginMenu("QGIS 3&4 MCP", self.action)
        if self.toolbar:
            del self.toolbar
            self.toolbar = None


def classFactory(iface):
    return QgisMCPPlugin(iface)
