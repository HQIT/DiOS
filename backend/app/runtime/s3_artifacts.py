"""S3 file objects through boto3; runtime working directories remain local."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from .artifacts import Blob
from .database import RuntimeErrorCode

def is_s3_file_provider(name):
    return re.fullmatch(r's3-files-v1:[0-9a-f]{32}', name) is not None

class S3Artifacts:
    def __init__(self, config, *, client=None):
        from botocore.config import Config
        import boto3
        if set(config)-{'endpoint_url','region','bucket','prefix','addressing_style'} or not config.get('bucket'):
            raise ValueError('Invalid S3 file storage configuration')
        self.bucket=config['bucket'];self.prefix=config.get('prefix','dios-files').strip('/')
        self.name='s3-files-v1:'+hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()[:32]
        self.client=client or boto3.client('s3',endpoint_url=config.get('endpoint_url'),region_name=config.get('region','us-east-1'),
            config=Config(signature_version='s3v4',s3={'addressing_style':config.get('addressing_style','path')},
                connect_timeout=5,read_timeout=30,retries={'mode':'standard','max_attempts':2},
                request_checksum_calculation='when_required',response_checksum_validation='when_required'))
    def object_key(self,key):
        if not re.fullmatch('[0-9a-f]{64}',key):raise RuntimeErrorCode('INVALID_ARTIFACT_KEY')
        return (self.prefix+'/' if self.prefix else '')+key
    def put(self,chunks,*,expected_digest=None):
        h=hashlib.sha256();size=0
        with tempfile.TemporaryFile() as f:
            for chunk in chunks:
                if not isinstance(chunk,bytes):raise RuntimeErrorCode('BINARY_CHUNKS_REQUIRED')
                size+=len(chunk)
                if size>1048576:raise RuntimeErrorCode('INVALID_FILE_SIZE')
                h.update(chunk);f.write(chunk)
            key=h.hexdigest()
            if expected_digest is not None and key!=expected_digest:raise RuntimeErrorCode('ARTIFACT_DIGEST_MISMATCH')
            from botocore.exceptions import ClientError,BotoCoreError
            try:
                try:self.client.head_object(Bucket=self.bucket,Key=self.object_key(key))
                except ClientError as exc:
                    if str(exc.response.get('Error',{}).get('Code')) not in {'404','NoSuchKey','NotFound'}:raise
                    f.seek(0)
                    self.client.put_object(Bucket=self.bucket,Key=self.object_key(key),Body=f,ContentLength=size)
                blob=self.verify(key)
                if blob.size!=size:raise RuntimeErrorCode('ARTIFACT_DIGEST_MISMATCH')
                return blob
            except (ClientError,BotoCoreError) as exc:raise RuntimeErrorCode('OBJECT_STORAGE_UNAVAILABLE') from exc
    def read(self,key):
        from botocore.exceptions import ClientError,BotoCoreError
        try:
            response=self.client.get_object(Bucket=self.bucket,Key=self.object_key(key))
            body=response['Body']
            try:
                while chunk:=body.read(65536):yield chunk
            finally:body.close()
        except (ClientError,BotoCoreError) as exc:raise RuntimeErrorCode('OBJECT_STORAGE_UNAVAILABLE') from exc
    def verify(self,key):
        h=hashlib.sha256();size=0
        for chunk in self.read(key):h.update(chunk);size+=len(chunk)
        if h.hexdigest()!=key:raise RuntimeErrorCode('ARTIFACT_DIGEST_MISMATCH')
        return Blob(key,size,key)

def file_provider(local):
    config=os.environ.get('DIOS_FILE_STORAGE_CONFIG')
    if not config:return local
    return S3Artifacts(json.loads(Path(config).read_text()))
