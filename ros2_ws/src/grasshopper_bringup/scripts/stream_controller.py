#!/usr/bin/env python3
"""Start and stop the whole camera rig through ROS component composition."""

import json

from composition_interfaces.srv import LoadNode, UnloadNode
import rclpy
from rclpy.callback_groups import MutuallyExclusiveCallbackGroup
from rclpy.node import Node
from rclpy.parameter import Parameter
from std_srvs.srv import SetBool


class StreamController(Node):
    def __init__(self, **kwargs):
        super().__init__('camera_stream_controller', **kwargs)
        self.components = json.loads(self.declare_parameter('components', '[]').value)
        if not self.components:
            raise ValueError('At least one camera component must be configured')
        container = self.declare_parameter('container', '/grasshopper_container').value
        # Replies must be handled while the mutually exclusive service/startup
        # callback is awaiting them. That group also serializes stream changes.
        self.client_group = MutuallyExclusiveCallbackGroup()
        self.loader = self.create_client(
            LoadNode, f'{container}/_container/load_node', callback_group=self.client_group)
        self.unloader = self.create_client(
            UnloadNode, f'{container}/_container/unload_node', callback_group=self.client_group)
        self.loaded = {}
        self.service = self.create_service(SetBool, '/camera/start_stop', self.set_stream)
        self.startup = self.create_timer(0.1, self.start_initial_stream)

    async def start_initial_stream(self):
        self.startup.cancel()
        success, message = await self.start_stream()
        if success:
            self.get_logger().info(message)
        else:
            self.get_logger().error(message)

    async def call_container(self, client, request):
        if not client.wait_for_service(timeout_sec=10.0):
            raise RuntimeError(f'Component service unavailable: {client.srv_name}')
        # Wait for the actual result: timing out a load could leave an active
        # camera whose component ID is unknown to the controller.
        response = await client.call_async(request)
        if response is None:
            raise RuntimeError('Component service returned no response')
        if not response.success:
            raise RuntimeError(response.error_message or 'Component operation failed')
        return response

    async def start_stream(self):
        if len(self.loaded) == len(self.components):
            return True, 'Camera stream is already running'
        try:
            for index, component in enumerate(self.components):
                if index in self.loaded:
                    continue
                request = LoadNode.Request()
                request.package_name = component['package']
                request.plugin_name = component['plugin']
                request.node_name = component['name']
                request.node_namespace = component['namespace']
                request.parameters = [
                    Parameter(name, value=value).to_parameter_msg()
                    for name, value in component['parameters'].items()
                ]
                request.extra_arguments = [
                    Parameter('use_intra_process_comms', value=True).to_parameter_msg()
                ]
                response = await self.call_container(self.loader, request)
                self.loaded[index] = response.unique_id
        except Exception as error:
            # Release any cameras loaded before the failure so a retry can
            # initialize the complete synchronized rig afresh.
            stopped, cleanup_message = await self.stop_stream()
            message = f'Failed to start camera stream: {error}'
            if not stopped:
                message += f'; {cleanup_message}'
            return False, message
        return True, 'Camera stream started'

    async def stop_stream(self):
        if not self.loaded:
            return True, 'Camera stream is already stopped'
        errors = []
        for index, unique_id in reversed(list(self.loaded.items())):
            request = UnloadNode.Request()
            request.unique_id = unique_id
            try:
                await self.call_container(self.unloader, request)
                del self.loaded[index]
            except Exception as error:
                errors.append(str(error))
        if errors:
            return False, 'Failed to stop camera stream: ' + '; '.join(errors)
        return True, 'Camera stream stopped'

    async def set_stream(self, request, response):
        if request.data:
            response.success, response.message = await self.start_stream()
        else:
            response.success, response.message = await self.stop_stream()
        return response


def main(args=None):
    rclpy.init(args=args)
    node = StreamController()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
