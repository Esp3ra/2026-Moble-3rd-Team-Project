import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import cv2
import numpy as np

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from vision import Calibration, Detection, Detector


def textured_scene():
    rng=np.random.default_rng(20)
    image=np.full((480,640,3),32,np.uint8)
    tile=rng.integers(40,240,(150,180,3),dtype=np.uint8)
    tile=cv2.GaussianBlur(tile,(3,3),0)
    for i in range(25):
        x,y=rng.integers([12,12],[168,138])
        cv2.circle(tile,(int(x),int(y)),int(rng.integers(3,9)),(0,0,0),-1)
    cv2.putText(tile,"BODY 7",(15,80),cv2.FONT_HERSHEY_SIMPLEX,.8,(250,250,250),2)
    image[150:300,210:390]=tile
    return image


class VisionTests(unittest.TestCase):
    def setUp(self):
        cv2.setRNGSeed(11)

    def test_template_translation_and_rotation(self):
        frame=textured_scene()
        detector=Detector()
        detector.teach(frame,(210,150,180,150))
        for rotation,dx,dy in ((0,50,35),(18,-40,40),(-12,50,-40)):
            transform=cv2.getRotationMatrix2D((300,225),rotation,1.)
            transform[:,2]+=[dx,dy]
            moved=cv2.warpAffine(frame,transform,(640,480),borderValue=(32,32,32))
            observation=detector.detect(moved,timestamp=12.)
            self.assertIsNotNone(observation)
            self.assertLess(np.linalg.norm(np.array(observation.center_px)-[300+dx,225+dy]),2.)
            self.assertAlmostEqual(observation.yaw_deg,-rotation,delta=2.)
            self.assertEqual(observation.timestamp,12.)

    def test_absence_occlusion_and_bad_teaching(self):
        detector=Detector()
        with self.assertRaises(ValueError):
            detector.teach(np.zeros((100,100,3),np.uint8),(0,0,100,100))
        frame=textured_scene()
        detector.teach(frame,(210,150,180,150))
        self.assertIsNone(detector.detect(np.zeros_like(frame)))
        frame[145:310,200:375]=0
        self.assertIsNone(detector.detect(frame))
        detector.clear()
        self.assertFalse(detector.is_taught)

    def test_color_translation_and_ambiguity(self):
        frame=np.full((300,400,3),30,np.uint8)
        cv2.rectangle(frame,(50,80),(120,140),(0,180,0),-1)
        detector=Detector()
        detector.teach(frame,(45,75,81,71),"color")
        detection=detector.detect(frame)
        self.assertIsNotNone(detection)
        np.testing.assert_allclose(detection.center_px,(85,110),atol=.1)
        self.assertEqual(detection.yaw_deg,0.)
        cv2.rectangle(frame,(220,150),(290,210),(0,180,0),-1)
        self.assertIsNone(detector.detect(frame))

    def test_template_save_load(self):
        frame=textured_scene()
        first=Detector()
        first.teach(frame,(210,150,180,150))
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/"target.npz"
            first.save(path)
            second=Detector()
            second.load(path)
            np.testing.assert_allclose(second.detect(frame).center_px,first.detect(frame).center_px)

    def test_duplicate_templates_are_ambiguous(self):
        frame=textured_scene()
        detector=Detector()
        detector.teach(frame,(210,150,180,150))
        duplicate=np.full_like(frame,32)
        duplicate[50:200,30:210]=frame[150:300,210:390]
        duplicate[240:390,400:580]=frame[150:300,210:390]
        self.assertIsNone(detector.detect(duplicate))

    def test_calibration_position_and_orientation(self):
        image=[[0,0],[640,0],[640,480],[0,480],[320,240]]
        # robot X=-image Y / 2 + 100; robot Y=image X / 2 - 100
        robot=[[100-p[1]/2,-100+p[0]/2] for p in image]
        calibration=Calibration().fit(image,robot)
        observation=Detection((300,200),30,np.zeros((4,2)),1.,1.,"template")
        x,y,yaw=calibration.map_detection(observation)
        np.testing.assert_allclose((x,y),(0,50),atol=1e-5)
        self.assertAlmostEqual(yaw,120,places=5)
        with self.assertRaises(ValueError):
            calibration.map_point((641,100))
        self.assertFalse(calibration.contains((math.nan,100)))
        restored=Calibration.from_dict(json.loads(json.dumps(calibration.to_dict())))
        np.testing.assert_allclose(restored.map_point((300,200)),(0,50),atol=1e-5)

    def test_degenerate_calibration_rejected(self):
        for image in ([[0,0],[10,0],[20,0],[30,0]], [[0,0],[100,0],[100,100],[0,0]]):
            with self.assertRaises(ValueError):
                Calibration().fit(image,[[0,0],[10,0],[10,10],[0,10]])
        with self.assertRaises(ValueError):
            Calibration.from_dict({"version":99})


if __name__=="__main__":
    unittest.main()
