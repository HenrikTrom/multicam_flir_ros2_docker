"""Exercise the real ROS service against a simulated component manager."""

import importlib.util
import json
from pathlib import Path
import threading
import unittest
import uuid

from composition_interfaces.srv import LoadNode, UnloadNode
from rclpy.context import Context
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.parameter import Parameter
from std_srvs.srv import SetBool


spec = importlib.util.spec_from_file_location(
    'stream_controller', Path(__file__).parents[1] / 'scripts' / 'stream_controller.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TestStreamController(unittest.TestCase):
    def setUp(self):
        self.context = Context()
        self.context.init()
        namespace = '/test_stream_' + uuid.uuid4().hex
        self.manager = Node('container', namespace=namespace, context=self.context)
        self.loads = []
        self.unloads = []
        self.fail_load = None
        self.fail_unload = None
        self.next_id = 1
        self.initial_loaded = threading.Event()
        container = self.manager.get_fully_qualified_name()
        self.manager.create_service(LoadNode, container + '/_container/load_node', self.load)
        self.manager.create_service(UnloadNode, container + '/_container/unload_node', self.unload)
        self.components = [{
            'package': 'test_driver', 'plugin': 'test_driver::Camera',
            'name': f'camera_{index}', 'namespace': '/grasshopper',
            'parameters': {'serial_number': str(index), 'gain': 14.0, 'enabled': True},
        } for index in range(2)]
        service = namespace + '/start_stop'
        self.controller = module.StreamController(
            context=self.context,
            parameter_overrides=[
                Parameter('container', value=container),
                Parameter('components', value=json.dumps(self.components)),
            ],
            cli_args=['--ros-args', '-r', f'/camera/start_stop:={service}'])
        self.controller.startup.cancel()
        self.caller = Node('caller', namespace=namespace, context=self.context)
        self.client = self.caller.create_client(SetBool, service)
        self.executor = SingleThreadedExecutor(context=self.context)
        for node in (self.manager, self.controller, self.caller):
            self.executor.add_node(node)
        self.thread = threading.Thread(target=self.executor.spin, daemon=True)
        self.thread.start()
        self.assertTrue(self.client.wait_for_service(timeout_sec=5))

    def tearDown(self):
        self.executor.shutdown(timeout_sec=5)
        self.thread.join(timeout=5)
        for node in (self.caller, self.controller, self.manager):
            node.destroy_node()
        self.context.shutdown()

    def load(self, request, response):
        self.loads.append(request)
        response.success = request.node_name != self.fail_load
        if response.success:
            response.unique_id = self.next_id
            self.next_id += 1
            if len(self.loads) == len(self.components):
                self.initial_loaded.set()
        else:
            response.error_message = 'simulated camera initialization failure'
        return response

    def unload(self, request, response):
        self.unloads.append(request.unique_id)
        response.success = request.unique_id != self.fail_unload
        if not response.success:
            response.error_message = 'simulated camera shutdown failure'
        return response

    def request(self, data):
        future = self.client.call_async(SetBool.Request(data=data))
        completed = threading.Event()
        future.add_done_callback(lambda _: completed.set())
        self.assertTrue(completed.wait(5), 'SetBool response timed out')
        return future.result()

    def test_start_stop_restart_and_idempotency(self):
        self.assertTrue(self.request(False).success)
        self.assertTrue(self.request(True).success)
        self.assertTrue(self.request(True).success)
        self.assertEqual(len(self.loads), 2)
        request = self.loads[0]
        self.assertEqual(request.package_name, 'test_driver')
        self.assertEqual(request.plugin_name, 'test_driver::Camera')
        self.assertEqual(request.node_namespace, '/grasshopper')
        self.assertEqual(
            {p.name: Parameter.from_parameter_msg(p).value for p in request.parameters},
            self.components[0]['parameters'])
        self.assertTrue(request.extra_arguments[0].value.bool_value)
        self.assertTrue(self.request(False).success)
        self.assertEqual(self.unloads, [2, 1])
        self.assertTrue(self.request(False).success)
        self.assertEqual(self.unloads, [2, 1])
        self.assertTrue(self.request(True).success)
        self.assertEqual(len(self.loads), 4)
        self.assertTrue(self.request(False).success)
        self.assertEqual(self.unloads, [2, 1, 4, 3])

    def test_automatic_start(self):
        self.controller.startup.reset()
        self.assertTrue(self.initial_loaded.wait(5))
        self.assertTrue(self.request(True).success)
        self.assertEqual(len(self.loads), 2)

    def test_failed_start_rolls_back_and_can_retry(self):
        self.fail_load = 'camera_1'
        response = self.request(True)
        self.assertFalse(response.success)
        self.assertIn('simulated camera initialization failure', response.message)
        self.assertEqual(self.unloads, [1])
        self.fail_load = None
        self.assertTrue(self.request(True).success)
        self.assertEqual(len(self.loads), 4)

    def test_failed_stop_attempts_every_camera_and_can_retry(self):
        self.assertTrue(self.request(True).success)
        self.fail_unload = 2
        response = self.request(False)
        self.assertFalse(response.success)
        self.assertIn('simulated camera shutdown failure', response.message)
        self.assertEqual(self.unloads, [2, 1])
        self.fail_unload = None
        self.assertTrue(self.request(False).success)
        self.assertEqual(self.unloads, [2, 1, 2])


if __name__ == '__main__':
    unittest.main()
