import io,json,os,unittest
from pathlib import Path
try:
    from botocore.exceptions import ClientError
    S3_AVAILABLE=True
except ImportError:
    S3_AVAILABLE=False
from app.runtime.s3_artifacts import S3Artifacts
from app.runtime.database import RuntimeErrorCode

class MemoryS3:
    def __init__(self):self.objects={}
    def head_object(self,Bucket,Key):
        if Key not in self.objects:raise ClientError({'Error':{'Code':'404'}},'HeadObject')
        return {}
    def put_object(self,Bucket,Key,Body,ContentLength):self.objects[Key]=Body.read()
    def get_object(self,Bucket,Key):return {'Body':io.BytesIO(self.objects[Key])}

@unittest.skipUnless(S3_AVAILABLE,'install requirements-s3.txt for S3 tests')
class S3FileTests(unittest.TestCase):
    def test_integrity_and_corruption_are_checked(self):
        client=MemoryS3();p=S3Artifacts({'bucket':'test'},client=client)
        blob=p.put([b'ab',b'cd']);self.assertEqual(blob.size,4)
        self.assertEqual(p.put([b'abcd']),blob)
        client.objects[p.object_key(blob.key)]=b'corrupt'
        with self.assertRaisesRegex(RuntimeErrorCode,'ARTIFACT_DIGEST_MISMATCH'):p.put([b'abcd'])
    def test_auth_failure_is_not_retried_as_create(self):
        class Denied(MemoryS3):
            def head_object(self,**kwargs):raise ClientError({'Error':{'Code':'403'}},'HeadObject')
        client=Denied();p=S3Artifacts({'bucket':'test'},client=client)
        with self.assertRaisesRegex(RuntimeErrorCode,'OBJECT_STORAGE_UNAVAILABLE'):p.put([b'abc'])
        self.assertEqual(client.objects,{})
    @unittest.skipUnless(os.getenv('DIOS_TEST_S3_CONFIG'),'explicit test storage configuration required')
    def test_real_s3_sdk_roundtrip(self):
        p=S3Artifacts(json.loads(Path(os.environ['DIOS_TEST_S3_CONFIG']).read_text()))
        data='中文资料与出处验证'.encode();blob=p.put([data[:2],data[2:]])
        self.assertEqual(b''.join(p.read(blob.key)),data)
        self.assertEqual(p.verify(blob.key),blob)
