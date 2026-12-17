import gc
import logging
import os
import signal
import time
import urllib.parse
from typing import List
from python_ms_core import Core
from python_ms_core.core.queue.models.queue_message import QueueMessage
from python_ms_core.core.auth.models.permission_request import PermissionRequest
from .validation import Validation
from .models.queue_message_content import Upload, ValidationResult
from .config import Settings
import threading
import python_osw_validation

logging.basicConfig()
logger = logging.getLogger('OSW_VALIDATOR')
logger.setLevel(logging.INFO)


class OSWValidator:
    _settings = Settings()

    def __init__(self):
        # Keep Service Bus receiver and lock renewal in the parent process while
        # long-running sanitization work runs in a Linux forked child process.
        os.environ["TOPIC_CALLBACK_EXECUTION_MODE"] = "process"
        os.environ["TOPIC_CALLBACK_PROCESS_START_METHOD"] = "fork"
        os.environ["TOPIC_CALLBACK_PROCESS_FALLBACK_MODE"] = "error"
        self.core = Core()

        ## Print the core version
        print(f'Core version: {self.core.__version__}')
        options = {
            'provider': self._settings.auth_provider,
            'api_url': self._settings.auth_permission_url
        }
        listening_topic_name = self._settings.event_bus.upload_topic or ''
        self.subscription_name = self._settings.event_bus.upload_subscription or ''
        self.listening_topic = self.core.get_topic(topic_name=listening_topic_name, max_concurrent_messages=self._settings.max_concurrent_messages)
        self.logger = self.core.get_logger()
        self.storage_client = self.core.get_storage_client()
        self.auth = self.core.get_authorizer(config=options)
        self._shutdown_triggered = threading.Event()
        self.listener_thread = threading.Thread(target=self.start_listening, daemon=True)
        self.listener_thread.start()

    def start_listening(self):
        def process(message) -> None:
            if message is not None:
                queue_message = QueueMessage.to_dict(message)
                upload_message = Upload.data_from(queue_message)
                self.validate(received_message=upload_message)

        self.listening_topic.subscribe(subscription=self.subscription_name, callback=process, max_receivable_messages=self._settings.max_receivable_messages)
        if self._settings.max_receivable_messages > 0:
            logger.info('Listener finished processing available messages; stopping server/container.')
            self._stop_server_and_container(delay_seconds=2)

    def validate(self, received_message: Upload):
        tdei_record_id: str = ''
        status_sent = False
        try:
            tdei_record_id = received_message.message_id
            logger.info(f'Received message for : {tdei_record_id} Message received for OSW validation! Core version: {Core.__version__}')

            if received_message.data.file_upload_path is None:
                error_msg = 'Request does not have valid file path specified.'
                logger.error(f'{tdei_record_id}, {error_msg} !')
                raise Exception(error_msg)

            if 'VALIDATION_ONLY' not in received_message.message_type:
                if self.has_permission(roles=['tdei-admin', 'poc', 'osw_data_generator'],
                                       queue_message=received_message) is None:
                    error_msg = 'Unauthorized request !'
                    logger.error(f'{tdei_record_id}, {error_msg}, {received_message}')
                    raise Exception(error_msg)

            file_upload_path = urllib.parse.unquote(received_message.data.file_upload_path)
            if file_upload_path:
                validation_result = Validation(file_path=file_upload_path, storage_client=self.storage_client)
                result = validation_result.validate()
                self.send_status(result=result, upload_message=received_message)
                status_sent = True
            else:
                raise Exception('File entity not found')
        except Exception as e:
            logger.error(f'{tdei_record_id} Error occurred while validating OSW request, {e}')
            result = ValidationResult()
            result.is_valid = False
            result.validation_message = f'Error occurred while validating OSW request {e}'
            self.send_status(result=result, upload_message=received_message)
            status_sent = True
        finally:
            if status_sent:
                logger.info('Validation status sent for %s.', tdei_record_id)
            else:
                logger.warning('Validation status was not sent for %s.', tdei_record_id)

    def send_status(self, result: ValidationResult, upload_message: Upload):
        upload_message.data.success = result.is_valid
        upload_message.data.message = result.validation_message
        resp_data = upload_message.data.to_json()
        resp_data['package'] = {
            'python-ms-core': Core.__version__,
            'python-osw-validation': python_osw_validation.__version__
        }

        data = QueueMessage.data_from({
            'messageId': upload_message.message_id,
            'messageType': upload_message.message_type,
            'data': resp_data
        })
        try:
            logger.info('Sending validation result to response topic.')
            self.core.get_topic(topic_name=self._settings.event_bus.validation_topic).publish(data=data)
            logger.info(f'Publishing message for : {upload_message.message_id}')
        except Exception as e:
            logger.error(f'Error occurred while publishing message for : {upload_message.message_id} with error: {e}')
        finally:
            gc.collect()


    def has_permission(self, roles: List[str], queue_message: Upload) -> bool:
        try:
            permission_request = PermissionRequest(
                user_id=queue_message.data.user_id,
                project_group_id=queue_message.data.tdei_project_group_id,
                permissions=roles,
                should_satisfy_all=False
            )
            response = self.auth.has_permission(request_params=permission_request)
            return response if response is not None else False
        except Exception as error:
            print('Error validating the request authorization:', error)
            return False

    def stop_listening(self):
        self._stop_server_and_container()
        if hasattr(self, 'listener_thread'):
            self.listener_thread.join(timeout=0) # Stop the thread during shutdown.Its still an attempt. Not sure if this will work.

    def _stop_server_and_container(self, delay_seconds: float = 0.0):
        """
        Attempt to gracefully stop the current process (stopping FastAPI/uvicorn and the Docker container).
        """
        logger.info('Gracefully stopping FastAPI/uvicorn and Docker container')
        if self._shutdown_triggered.is_set():
            logger.info('Server stop already in progress; skipping duplicate trigger.')
            return
        self._shutdown_triggered.set()
        logger.info('Server stop triggered; scheduling shutdown.')
        def _terminate():
            if delay_seconds:
                time.sleep(delay_seconds)
            try:
                logger.info('Sending SIGTERM to stop server/container.')
                os.kill(os.getpid(), signal.SIGTERM)
            except Exception as err:
                logger.warning(f'Error occurred while sending SIGTERM: {err}')
            finally:
                logger.info('Forcing process exit to stop server/container.')
                os._exit(0)

        threading.Thread(target=_terminate, daemon=True).start()
